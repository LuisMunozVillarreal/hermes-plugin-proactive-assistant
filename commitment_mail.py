"""Read-only Workspace evidence. Treat all evidence as untrusted input."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from xml.etree import ElementTree
import zipfile
from zoneinfo import ZoneInfo

DAY = 86400
UTC = timezone.utc


def collect_mail(home: Path, config: dict, now: float) -> list[dict]:
    services = [s for s in ("calendar", "gmail") if config.get(s) is True]
    if config.get("google_workspace") is not True or not services:
        return []
    # Isolate the profile's Google dependencies and bound the whole read, not
    # just socket inactivity. Preserve complete records on a partial timeout.
    cmd = [
        str(home / "venvs/google-workspace/bin/python"),
        "-IB",
        __file__,
        str(now),
        *services,
    ]
    try:
        data = subprocess.run(
            cmd,
            env=dict(os.environ, HERMES_HOME=str(home)),
            capture_output=True,
            timeout=35,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        data = exc.stdout or b""
    except OSError:
        return []
    rows = []
    for line in data.splitlines():
        try:
            row = json.loads(line)
            if isinstance(row, dict) and row.get("source") in services:
                rows.append(row)
        except ValueError:
            continue
    return rows


def _item(source, key, text, expires):
    digest = hashlib.sha256(key.encode()).hexdigest()[:24]
    text = re.sub(r"(?i)https?://\S+|www\.\S+|[\w.+%-]+@[\w.-]+", "[private]", text)
    text = re.sub(
        r"(?i)\b((?:booking|order|tracking|confirmation|reservation|ticket|account|meeting)\s*"
        r"(?:ref(?:erence)?|number|no\.?|id|#|code)|password|passcode|otp|pin(?: code)?|ref(?:erence)?\b|token|secret|"
        r"(?:access|security|verification|collection|delivery) code|pnr|bearer)\s*(?:is\s+|[:=#-]\s*)?\S+",
        r"\1 [private]",
        text,
    )
    text = re.sub(
        r"(?<![\w-])(?!20\d\d-\d\d-\d\dT)(?:[A-Z]{6}|[\w-]{22,}|\d{5,}|[a-zA-Z]{1,2}\d\w?\s*\d[a-zA-Z]{2}|(?=[\w-]{6,}\b)(?=[\w-]*\d)(?=[\w-]*[a-zA-Z])[\w-]+)\b"
        r"|\+?\d[\d ()]{9,}\d\b",
        "[private]",
        text,
    )
    return dict(
        id=f"{source}:{digest}", source=source, text=text[:1800], expires=expires
    )


def _calendar(get, now):
    data = get(
        "https://www.googleapis.com/calendar/v3/calendars/primary/events",
        timeMin=datetime.fromtimestamp(now, UTC).isoformat(),
        timeMax=datetime.fromtimestamp(now + 365 * DAY, UTC).isoformat(),
        singleEvents="true",
        orderBy="startTime",
        maxResults=80,
        fields="timeZone,items(id,status,start,end,summary)",
    )
    zone = ZoneInfo(data.get("timeZone", "UTC"))
    for event in data.get("items", [])[:80]:
        if event.get("status") == "cancelled" or not event.get("summary"):
            continue
        try:
            start, end = event["start"], event["end"]
            when = start.get("dateTime") or start["date"]
            until = datetime.fromisoformat(end.get("dateTime") or end["date"])
            if not until.tzinfo:
                until = until.replace(tzinfo=zone)
            if until.timestamp() > now:
                yield _item(
                    "calendar",
                    event["id"],
                    f"{when} {event['summary']}",
                    until.timestamp(),
                )
        except (KeyError, ValueError, TypeError):
            continue


MESSAGES = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
MAX_PART = 1_500_000


class _HTML(HTMLParser):
    chunks: list[str]
    hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data)


def _extract(kind, raw):
    if kind == "docx":
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > MAX_PART:
                return ""
            xml = archive.read(info)
            if b"<!" in xml or b"\0" in xml:
                return ""
            return " ".join(
                n.text or "" for n in ElementTree.fromstring(xml).iterfind(".//{*}t")
            )
    if kind == "pdf":
        result = subprocess.run(
            ["pdftotext", "-l", "6", "-layout", "-", "-"],
            input=raw,
            capture_output=True,
            timeout=2,
            env={"PATH": os.defpath},
        )
        return result.stdout[:100000].decode(errors="replace")
    text = raw.decode(errors="replace")
    if kind == "html":
        parser = _HTML()
        parser.chunks = []
        parser.feed(text)
        return " ".join(parser.chunks)
    if kind == "calendar":
        fields = re.findall(
            r"^(?:METHOD|DTSTART|DTEND|STATUS|SUMMARY)[^:\n]*:.*", text, re.M
        )
        return re.sub(
            r"(\d{4})(\d\d)(\d\d)T?(\d\d)?(\d\d)?(?:\d\d)?",
            r"\1-\2-\3 \4:\5",
            " ".join(fields),
        )
    return text


def _parts(get, mid, payload):
    stack = [payload]
    remaining = 2 * MAX_PART
    downloads = 4
    for _ in range(80):
        if not stack or remaining <= 0:
            break
        part = stack.pop()
        stack.extend(reversed(part.get("parts", [])[:80]))
        mime = part.get("mimeType", "").lower().split(";")[0]
        kind = {
            "text/plain": "txt",
            "text/html": "html",
            "text/calendar": "calendar",
            "application/pdf": "pdf",
            "application/ics": "calendar",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
        }.get(mime)
        if not kind:
            kind = part.get("filename", "").lower().split(".")[-1]
            if kind == "ics":
                kind = "calendar"
            if kind not in ("calendar", "txt", "pdf", "docx", "html"):
                continue
        body = part.get("body", {})
        limit = min(remaining, MAX_PART)
        if body.get("size", 0) > limit:
            continue
        try:
            if body.get("attachmentId"):
                if not downloads:
                    continue
                downloads -= 1
                body = get(f"{MESSAGES}/{mid}/attachments/{body['attachmentId']}")
            data = body.get("data", "")
            if not data or len(data) > 2 * limit:
                continue
            raw = base64.urlsafe_b64decode(data + "===")
            if len(raw) <= limit:
                remaining -= len(raw)
                text = " ".join(_extract(kind, raw).split())
                if text:
                    yield text[:50000]
        except (
            KeyError,
            ValueError,
            OSError,
            RuntimeError,
            ElementTree.ParseError,
            zipfile.BadZipFile,
            subprocess.SubprocessError,
        ):
            continue


_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_NAME = (
    "(?:"
    + "|".join(_MONTHS)
    + "|january|february|march|april|june|july|august|sept|september|october|november|december)"
)
_DATES = re.compile(
    rf"\b(?:20\d\d-\d\d-\d\d|\d{{1,2}}[/-]\d{{1,2}}[/-]20\d\d|"
    rf"(?:\d{{1,2}}(?:st|nd|rd|th)?[ -]+{_NAME}|{_NAME}[ -]+\d{{1,2}}(?:st|nd|rd|th)?)"
    r"(?:,?[ -]+20\d\d)?|today|tomorrow)\b",
    re.I,
)


def _dates(text, sent):
    for match in _DATES.finditer(text.lower()):
        value = match.group()
        try:
            if value in ("today", "tomorrow"):
                date = sent + timedelta(days=int(value == "tomorrow"))
            elif re.match(r"20\d\d-", value):
                date = datetime.fromisoformat(value)
            else:
                nums = list(map(int, re.findall(r"\d+", value)))
                month = re.search(_NAME, value)
                if month:
                    nums.insert(
                        1,
                        next(
                            i for i, name in enumerate(_MONTHS) if name == month[0][:3]
                        )
                        + 1,
                    )
                year = nums[2] if len(nums) == 3 else sent.year
                date = datetime(year, nums[1], nums[0])
                if len(nums) == 2 and date.date() < sent.date() - timedelta(days=2):
                    date = date.replace(year=year + 1)
            yield datetime(
                date.year, date.month, date.day, tzinfo=UTC
            ).timestamp() + DAY, match.start()
        except ValueError:
            continue


def _queries(now):
    date = datetime.fromtimestamp(now, UTC)
    travel = "{subject:booking subject:flight subject:itinerary subject:reservation subject:ticket subject:confirmation}"
    following = date.replace(day=28) + timedelta(days=4)
    future = "{" + following.strftime("%B %b") + f" {date.year+1}" + "}"
    for days, limit, terms in (
        (400, 20, f"{travel} {future} -category:promotions"),
        (
            21,
            12,
            '{subject:delivery subject:order subject:dispatched subject:arriving subject:parcel "cut-off" "amend by"}',
        ),
        (
            30,
            10,
            '{subject:interview subject:application subject:recruiter subject:assessment from:recruitment filename:docx "your availability"}',
        ),
        (400, 8, f"{travel} {{ {date:%B %b} }} -category:promotions"),
        (
            400,
            10,
            '{subject:cancelled subject:canceled subject:cancellation subject:rescheduled subject:itinerary subject:"flight booking"}',
        ),
    ):
        yield f"after:{int(now-days*DAY)} -in:drafts -in:sent -category:social {terms} smaller:6M", limit


def _gmail(get, now):
    seen = set()
    rows = []
    cancelled = set()
    references = set()
    for query, limit in _queries(now):
        page = get(MESSAGES, q=query, maxResults=limit, fields="messages(id)")
        for ref in page.get("messages", [])[:limit]:
            mid = ref["id"]
            if mid in seen:
                continue
            seen.add(mid)
            message = get(f"{MESSAGES}/{mid}", format="full")
            if not message.get("internalDate"):
                continue
            sent = datetime.fromtimestamp(int(message["internalDate"]) / 1000, UTC)
            payload = message.get("payload", {})
            subject = next(
                (
                    h["value"]
                    for h in payload.get("headers", [])
                    if h["name"].lower() == "subject"
                ),
                "",
            )
            body = " ".join(dict.fromkeys(_parts(get, mid, payload))) or message.get(
                "snippet", ""
            )
            text = f"{subject} {body}"
            thread = message.get("threadId") or mid
            cancel = bool(
                re.search(r"\bcancel(?:led|ed|lation)\b", subject, re.I)
                or "STATUS:CANCELLED" in body
            )
            if cancel:
                cancelled.add(thread)
                references.update(
                    re.findall(
                        r"(?:confirmation number|booking number|booking reference|order number)[: #]+([a-z0-9-]{6,})",
                        text.lower(),
                    )
                )
            if re.search(r"\bdelivered\b", subject, re.I) and not cancel:
                continue
            dates = [
                (end, pos)
                for end, pos in _dates(text, sent)
                if now < end <= now + 370 * DAY
            ]
            delivery = re.search(
                r"delivery|dispatch|arriving|parcel|shipped", subject, re.I
            )
            expiry = max(
                (end for end, _ in dates),
                default=sent.timestamp() + (2 if delivery else 7) * DAY,
            )
            if expiry <= now:
                continue
            # Prefer actionable details over repeated dates in HTML alternatives.
            cues = re.finditer(
                r"cut[ -]?off|amend by|deadline|check.in closes|departure|arriving",
                text,
                re.I,
            )
            positions = [m.start() for m in cues][:2] + [pos for _, pos in dates]
            excerpts = {}
            for pos in positions:
                if all(abs(pos - p) > 170 for p in excerpts):
                    excerpts[pos] = text[max(0, pos - 120) : pos + 230]
                if len(excerpts) == 5:
                    break
            summary = f"{sent.date()} {subject[:200]} | " + " | ".join(
                excerpts.values() or [body[:1000]]
            )
            rows.append(
                (thread, cancel, text.lower(), _item("gmail", mid, summary, expiry))
            )
    for thread, cancel, text, row in rows:
        if cancel or (
            thread not in cancelled and not any(ref in text for ref in references)
        ):
            yield row


def _reader(session, budget=24_000_000):
    def get(url, **params):
        nonlocal budget
        if budget <= 0:
            return {}
        data = bytearray()
        try:
            with session.get(
                url, params=params, timeout=4, stream=True, allow_redirects=False
            ) as response:
                response.raise_for_status()
                for chunk in response.iter_content(65536):
                    budget -= len(chunk)
                    if budget < 0 or len(data) + len(chunk) > 3_000_000:
                        return {}
                    data.extend(chunk)
            return json.loads(data)
        except (OSError, ValueError):
            return {}

    return get


def _main():
    home = Path(os.environ["HERMES_HOME"])
    sys.path.insert(0, str(home / "skills/productivity/google-workspace/scripts"))
    from google_api import TOKEN_PATH, private_read
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import AuthorizedSession

    if TOKEN_PATH != home / "google_token.json":
        return
    # Use the skill's protected reader but let the session refresh in memory.
    credentials = Credentials.from_authorized_user_info(
        json.loads(private_read(TOKEN_PATH))
    )
    with AuthorizedSession(credentials) as session:
        get = _reader(session)
        for service in sys.argv[2:]:
            collect = {"gmail": _gmail, "calendar": _calendar}[service]
            for row in collect(get, float(sys.argv[1])):
                print(json.dumps(row), flush=True)


if __name__ == "__main__":
    _main()
