"""Read bounded context. Treat all returned text as untrusted data."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess

_DAY = 86400
_LIMIT = 800
_INTERNAL = (
    "[system",
    "[internal",
    "[context summary",
    "[session summary",
    "[your active task list",
    "<system",
    "<internal",
    "<think>",
)


def _item(source: str, key: str, text: str) -> dict:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return {"id": f"{source}:{digest}", "source": source, "text": text[:_LIMIT]}


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value == value.strip()


def _chat(path, config, now, limit=20):
    owner, chats = config.get("owner_id"), config.get("chat_ids")
    guild = config.get("discord_guild_id")
    if not _identifier(owner):
        return []
    if "discord_guild_id" in config:
        if not _identifier(guild) or "chat_ids" in config:
            return []
        scope = """s.chat_type='thread' AND s.chat_id != ? AND
            json_extract(CASE WHEN json_valid(s.origin_json) THEN s.origin_json END, '$.scope_id') = ?"""
        params = (config.get("target", "").removeprefix("discord:"), guild)
    elif not (
        isinstance(chats, list)
        and 0 < len(chats) <= 64
        and all(map(_identifier, chats))
    ):
        return []
    try:
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            # Older Hermes stores lack some message visibility flags.
            columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
            flags = {
                "active": "m.active=1",
                "observed": "COALESCE(m.observed,0)=0",
                "compacted": "COALESCE(m.compacted,0)=0",
                "_compressed_summary": "COALESCE(m._compressed_summary,0)=0",
                "display_kind": "COALESCE(m.display_kind,'') IN ('','text','message')",
            }
            extra = "".join(
                " AND " + expr for name, expr in flags.items() if name in columns
            )
            if guild is None:
                slots = ",".join("?" for _ in chats)
                scope = f"s.chat_id COLLATE BINARY IN ({slots})"
                params = chats
            # Sample IDs across threads, days and roles before fetching excerpts.
            # A busy thread must not exhaust the lookback with today's replies.
            sql = f"""
                WITH sample AS (
                    SELECT m.id, s.chat_id, row_number() OVER (
                        PARTITION BY s.chat_id, m.role, CAST(m.timestamp / ? AS INTEGER)
                        ORDER BY m.timestamp DESC, m.id DESC
                    ) AS position
                    FROM messages m JOIN sessions s ON s.id=m.session_id
                    WHERE s.user_id COLLATE BINARY = ? AND {scope}
                      AND lower(s.source)='discord'
                      AND m.timestamp BETWEEN ? AND ? AND m.role IN ('user','assistant')
                      AND typeof(m.content)='text' {extra}
                    ORDER BY position, m.timestamp DESC, m.id DESC LIMIT 1024
                )
                SELECT m.id, m.role, substr(m.content,1,?), sample.chat_id, sample.position, m.timestamp
                FROM sample JOIN messages m ON m.id=sample.id
                ORDER BY m.timestamp DESC, m.id DESC
            """
            skip = _INTERNAL + (
                "[session metadata",
                "[metadata",
                "[notification",
                "[async delegation",
                "[important: background",
                "(the user sent a message with no text content)",
                "[background task",
                "[cron",
                "conversation info (untrusted metadata)",
                "sender (untrusted metadata)",
                "/ideas",
            )
            items, turns, replies = [], {}, {}
            for mid, role, text, chat, position, timestamp in db.execute(
                sql, (_DAY, owner, *params, now - 14 * _DAY, now, _LIMIT)
            ):
                text = text.strip()
                if role == "user":
                    text = text.partition("<memory-context>")[0].strip()
                    if text.startswith("[Triggering message id:"):
                        text = text.partition("\n")[2].strip()
                    text = text.partition("[User sent audio:")[0].strip()
                    text = text.removeprefix("[User sent a voice note]").strip()
                    if text.lower().startswith(skip):
                        continue
                    text = re.sub(r"^\[[^\]\s]{1,48}\]\s+", "", text)
                if text.lower().startswith("[voice message"):
                    if text.lower().startswith("[voice message:"):
                        text = text.partition(":")[2].removesuffix("]").strip()
                    else:
                        text = text.partition("]")[2].lstrip(": \n\t")
                    if not any(c.isalnum() for c in text):
                        continue
                lower = text.lower()
                if (
                    not text
                    or lower.startswith(skip)
                    or "proactive assistant #" in lower
                ):
                    continue
                label = (
                    chats.index(chat)
                    if guild is None
                    else hashlib.sha256(chat.encode()).hexdigest()[:12]
                )
                index = len(items)
                items.append(_item(f"chat-{label}", str(mid), f"{role}: {text}"))
                # Walking backwards, keep the final reply for each user turn.
                if role == "assistant":
                    replies.setdefault(chat, index)
                else:
                    brief = len(text.split()) <= 3 and len(text) < 24
                    age = (now - timestamp) / _DAY
                    band = 0 if age < 2 else 1 if age < 7 else 2
                    turns.setdefault((brief, chat), []).append(
                        (position, index, replies.pop(chat, None), band)
                    )

            # Take one substantial turn per project before repeats. Spread each
            # project's turns across days, then fill spare room with context.
            # Interleave recent, earlier this week and previous week requests so
            # that a burst of new threads cannot displace all older projects.
            bands = {}
            for (brief, chat), group in turns.items():
                for rank, (_, index, reply, band) in enumerate(sorted(group)):
                    bands.setdefault((brief, band), []).append((rank, index, reply))
            ranked = [
                (brief, order, band, index, reply)
                for (brief, band), group in bands.items()
                for order, (_, index, reply) in enumerate(sorted(group))
            ]
            chosen = set()
            for _, _, _, index, reply in sorted(ranked):
                if len(chosen) == limit:
                    break
                if reply is not None:
                    if len(chosen) == limit - 1:
                        continue
                    chosen.add(reply)
                chosen.add(index)
            for index, item in enumerate(items):
                if len(chosen) == limit:
                    break
                if item["text"].startswith("assistant: "):
                    chosen.add(index)
            return [items[i] for i in sorted(chosen, reverse=True)]
    except (sqlite3.Error, OSError, ValueError):
        return []


def _memories(home, now):
    path = home / "mnemosyne/data/mnemosyne.db"
    try:
        with closing(
            sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            for key, text in db.execute(
                """
                SELECT id,substr(content,1,450) FROM working_memory
                WHERE scope='global' AND veracity='stated' AND corrected_by IS NULL
                  AND superseded_by IS NULL AND typeof(content)='text'
                  AND (valid_until IS NULL OR date(valid_until)>=date(?,'unixepoch'))
                  AND datetime(timestamp)<=datetime(?,'unixepoch')
                ORDER BY timestamp DESC, id DESC LIMIT 4
            """,
                (now, now),
            ):
                if text.strip():
                    yield _item("mnemosyne", str(key), text.strip())
    except (sqlite3.Error, OSError, ValueError):
        return


def _dashboard(path, now):
    if path.suffix.lower() != ".json":
        return _snapshot(path, "dashboard")
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1048576:
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return []
        updated = datetime.fromisoformat(data.get("updated_at", ""))
        if not updated.tzinfo or not 0 <= now - updated.timestamp() <= 14 * _DAY:
            return []
        lines = []
        for group, flag, keys in [
            (
                "applications",
                "active",
                ("company", "role", "stage", "next_action", "due"),
            ),
            (
                "recruiter_follow_ups",
                "requires_action",
                ("context", "due", "reason", "status"),
            ),
        ]:
            for row in _rows(data.get(group), 100):
                if row.get(flag) is True:
                    fields = {
                        k: row[k][:100]
                        for k in keys
                        if isinstance(row.get(k), str) and row[k]
                    }
                    if fields:
                        lines.append(json.dumps(fields, ensure_ascii=False))
        text = "\n".join(lines)[:_LIMIT]
        return [_item("dashboard", f"{path}:{text}", text)] if text else []
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return []


def _snapshot(path, source):
    try:
        if not path.is_file() or path.is_symlink():
            return []
        with path.open(encoding="utf-8") as stream:
            text = stream.read(_LIMIT).strip()
        if text and "\0" not in text:
            return [_item(source, f"{path}:{text}", text)]
    except (OSError, ValueError):
        pass
    return []


def _json(argv):
    try:
        result = subprocess.run(
            argv,
            shell=False,
            check=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0 and len(result.stdout) <= 65536:
            return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        pass
    return None


def _gws(command, **params):
    data = _json(["gws", *command, "--params", json.dumps(params), "--format", "json"])
    return data if isinstance(data, dict) else {}


def _rows(data, limit):
    if isinstance(data, list):
        for row in data[:limit]:
            if isinstance(row, dict):
                yield row


def _github(owner=None):
    if owner is not None:
        if not _identifier(owner) or not owner.replace("-", "").isalnum():
            return
        results = _json(
            [
                "gh",
                "search",
                "prs",
                f"--owner={owner}",
                "--state=open",
                "--sort=updated",
                "--limit=5",
                "--json=title,url",
            ]
        )
        for row in _rows(results, 5):
            if _identifier(row.get("url")) and isinstance(row.get("title"), str):
                yield _item("pull-request", row["url"], f"{row['title']} {row['url']}")
        return
    issues = _json(
        [
            "gh",
            "search",
            "issues",
            "--assignee=@me",
            "--state=open",
            "--sort=updated",
            "--limit=5",
            "--json=title,url",
        ]
    )
    for issue in _rows(issues, 5):
        url, title = issue.get("url"), issue.get("title")
        if _identifier(url) and isinstance(title, str):
            yield _item("github", url, f"{title} {url}")
    prs = _json(
        [
            "gh",
            "search",
            "prs",
            "--review-requested=@me",
            "--state=open",
            "--sort=updated",
            "--limit=5",
            "--json=title,url",
        ]
    )
    for row in _rows(prs, 5):
        if _identifier(row.get("url")) and isinstance(row.get("title"), str):
            yield _item("pull-request", row["url"], f"{row['title']} {row['url']}")


def _workspace(home, service, now):
    cmd = [
        str(home / "venvs/google-workspace/bin/python"),
        str(home / "skills/productivity/google-workspace/scripts/google_api.py"),
    ]
    if service == "gmail":
        cmd.extend(
            [
                "gmail",
                "search",
                "in:inbox newer_than:7d -category:promotions -category:social",
                "--max",
                "3",
            ]
        )
    else:
        start = datetime.fromtimestamp(now, timezone.utc).isoformat()
        end = datetime.fromtimestamp(now + 7 * _DAY, timezone.utc).isoformat()
        cmd.extend(["calendar", "list", "--start", start, "--end", end, "--max", "5"])
    data = _json(cmd)
    if not isinstance(data, dict):
        return
    for row in _rows(data.get("items"), 3 if service == "gmail" else 5):
        if not _identifier(row.get("id")):
            continue
        if service == "gmail":
            text = ": ".join(
                x.strip()
                for x in (row.get("subject"), row.get("snippet"))
                if isinstance(x, str) and x.strip()
            )
        elif (
            row.get("status") != "cancelled"
            and _identifier(row.get("start"))
            and isinstance(row.get("summary"), str)
        ):
            text = f"{row['start']} {row['summary']}"
        else:
            continue
        if text:
            yield _item(service, row["id"], text[:400])


def _gmail(now):
    command = ["gmail", "users", "messages"]
    data = _gws(
        [*command, "list"],
        userId="me",
        maxResults=3,
        fields="messages(id)",
        q=f"in:inbox is:unread after:{int(now-_DAY)}",
    )
    for row in _rows(data.get("messages"), 3):
        mid = row.get("id")
        if not _identifier(mid) or not mid.isascii() or not mid.isalnum():
            continue
        message = _gws([*command, "get"], userId="me", id=mid, fields="snippet")
        snippet = message.get("snippet")
        if isinstance(snippet, str) and snippet.strip():
            yield _item("gmail", mid, snippet.strip())


def _calendar(now):
    data = _gws(
        ["calendar", "events", "list"],
        calendarId="primary",
        maxResults=5,
        timeMin=datetime.fromtimestamp(now, timezone.utc).isoformat(),
        timeMax=datetime.fromtimestamp(now + _DAY, timezone.utc).isoformat(),
        singleEvents=True,
        orderBy="startTime",
        fields="items(id,start,summary)",
    )
    for event in _rows(data.get("items"), 5):
        key, start, title = event.get("id"), event.get("start"), event.get("summary")
        if _identifier(key) and isinstance(start, dict) and isinstance(title, str):
            when = start.get("dateTime") or start.get("date")
            if _identifier(when):
                yield _item("calendar", key, f"{when} {title}")


def collect(home: Path, config: dict, now: float) -> list[dict]:
    items = []
    if config.get("memory") is True:
        items.extend(_snapshot(home / "memories" / "MEMORY.md", "memory"))
        items.extend(_snapshot(home / "memories" / "USER.md", "memory"))
    if config.get("mnemosyne") is True:
        items.extend(_memories(home, now))
    paths = config.get("dashboard_paths")
    if isinstance(paths, list):
        for name in paths[:4]:
            if isinstance(name, str) and name.strip():
                items.extend(_dashboard(home / name, now))
    if config.get("github") is True:
        items.extend(_github(config.get("github_owner")))
    for service, adapter in (("gmail", _gmail), ("calendar", _calendar)):
        if config.get(service) is True:
            items.extend(
                _workspace(home, service, now)
                if config.get("google_workspace") is True
                else adapter(now)
            )
    # Preserve room for every enabled source even after a busy day in chat.
    room = min(20, 24 - min(8, len(items)))
    chats = _chat(home / "state.db", config, now, room)[:room]
    if len(chats) + len(items) <= 24:
        return chats + items
    groups = {}
    for item in items:
        groups.setdefault(item["source"], []).append(item)
    extras = [
        group[i] for i in range(24) for group in groups.values() if len(group) > i
    ]
    return chats + extras[: 24 - len(chats)]
