"""Opt-in scoped activity signals and bounded event excerpts."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess

DAY = 86400


def _file(root, relative):
    path = root.resolve() / relative
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("unexpected archive path")
    return path


def _json(path):
    with path.open("rb") as stream:
        data = stream.read(1048577)
    if len(data) > 1048576:
        raise ValueError("snapshot too large")
    return json.loads(data)


def _open(path):
    # Read a checkpoint only. Avoid creating SQLite sidecars or ignoring WAL revocations.
    if Path(str(path) + "-wal").exists():
        raise ValueError("uncheckpointed archive")
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True))


def _signal(source, label, count, stamp, ttl=DAY):
    digest = hashlib.sha256(f"{source}:{stamp}:{count}".encode()).hexdigest()[:24]
    return dict(
        id=f"{source}:{digest}",
        source=source,
        text=f"{count} {label}",
        expires=stamp + ttl,
    )


def _whatsapp(home, source, now):
    groups = source == "whatsapp_groups"
    name = "archived_groups" if groups else "tracked_dms"
    pattern = (
        r"[0-9]+(?:-[0-9]+)?@g\.us"
        if groups
        else r"[0-9]+@(?:s\.whatsapp\.net|c\.us|lid)"
    )
    folder = home / "whatsapp-digest"
    filename = name.replace("_", "-") + ".json"
    if (folder / "config.json").exists():
        config = _json(_file(folder, "config.json"))
        path = Path(config["allowlist_path" if groups else "dm_allowlist_path"])
        if path.parent != folder or path.name not in (
            [filename] if groups else [filename, "tracked-dms-browser.json"]
        ):
            return
        filename = path.name
    doc = _json(_file(folder, filename))
    if not isinstance(doc, dict) or set(doc) != {name}:
        return
    rows = doc[name]
    if not isinstance(rows, list) or not 0 < len(rows) <= 500:
        return
    ids = set()
    keys = {"id", "name", "archived"} if groups else {"id", "name"}
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != keys
            or row.get("archived", True) is not True
        ):
            return
        if not re.fullmatch(pattern, row["id"]) or row["id"] in ids:
            return
        ids.add(row["id"])
    params = ",".join("?" for _ in ids)
    with _open(_file(home, "whatsapp-digest/messages.sqlite3")) as db:
        count, stamp = db.execute(
            f"""SELECT count(*), max(timestamp_ms) FROM messages
            WHERE chat_jid COLLATE BINARY IN ({params}) AND typeof(timestamp_ms)='integer'
            AND timestamp_ms > ? AND timestamp_ms <= ?""",
            (*ids, (now - DAY) * 1000, now * 1000),
        ).fetchone()
        events = db.execute(
            f"""SELECT timestamp_ms,substr(text,1,400) FROM messages
             WHERE chat_jid COLLATE BINARY IN ({params}) AND timestamp_ms>? AND timestamp_ms<=?
             ORDER BY timestamp_ms DESC LIMIT 500""",
            (*ids, (now - 7 * DAY) * 1000, now * 1000),
        ).fetchall()
    if events:
        kind = "group" if groups else "direct"
        item = _signal(
            source,
            f"WhatsApp {kind} messages archived in the past day.",
            count,
            (stamp or events[0][0]) / 1000,
        )
        from projects import clean

        for at, body in events:
            if not isinstance(body, str) or not re.search(
                r"(?i)\b(?:events?|tickets?|interview|meeting|tomorrow|entradas?|quedada|mañana|deadline|\d+:\d\d|\d+(?:st|nd|rd|th))\b",
                body,
            ):
                continue
            text = clean(body)
            if not text or re.search(
                r"(?i)\d{4,}|\b(?:pin|code|token|pass|clave|código)\b", text
            ):
                continue
            item["text"] += (
                " "
                + datetime.fromtimestamp(at / 1000, timezone.utc).date().isoformat()
                + ": "
                + text[:240]
            )
            if len(item["text"]) > 330:
                break
        return item


def _bridge(home, source, now):
    path = _file(home.parent, "services/call-log-receiver/state/archive.sqlite")
    calls = source == "bridge_calls"
    category = "calls" if calls else "sms"
    with _open(path) as db:
        if db.execute(
            "SELECT value FROM metadata WHERE key='environment'"
        ).fetchall() != [("production",)]:
            return
        count, stamp = db.execute(
            """
            SELECT count(*), max(json_extract(content,'$.timestamp')) FROM records
            WHERE category=? AND ambiguity=0 AND json_extract(content,'$.category')=category
            AND json_extract(content,'$.direction')=?
            AND (category='calls' OR json_type(content,'$.read')='false')
            AND json_type(content,'$.timestamp')='integer'
            AND json_extract(content,'$.timestamp') > ? AND json_extract(content,'$.timestamp') <= ?
            """,
            (
                category,
                "missed" if calls else "incoming",
                (now - DAY) * 1000,
                now * 1000,
            ),
        ).fetchone()
    if count:
        label = "missed calls" if calls else "incoming SMS marked unread at capture"
        return _signal(source, label + " in the past day.", count, stamp / 1000)


def _timestamp(value):
    dt = (
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        if isinstance(value, str)
        else None
    )
    if not dt or dt.tzinfo is None:
        raise ValueError("timezone required")
    return dt.timestamp()


def _dashboard(home, source, now):
    doc = _json(_file(home, "state/career-dashboard.json"))
    if not isinstance(doc, dict):
        return
    stamp = _timestamp(doc.get("updated_at"))
    if not now - DAY < stamp <= now:
        return
    today = datetime.fromtimestamp(now, timezone.utc).date()

    def due(section, flag):
        total = 0
        for row in doc.get(section, []):
            if isinstance(row, dict) and row.get(flag) is True and row.get("due"):
                try:
                    total += datetime.strptime(row["due"], "%Y-%m-%d").date() <= today
                except (TypeError, ValueError):
                    continue
        return total

    apps = due("applications", "active")
    people = due("recruiter_follow_ups", "requires_action")
    if apps or people:
        return _signal(
            source,
            f"application entries and {people} recruiter follow-ups due or overdue.",
            apps,
            stamp,
        )


def _github(repo, source, now):
    issues = source == "github_issues"
    query = (
        "issues?state=open&sort=updated&direction=desc&per_page=20"
        if issues
        else "actions/runs?status=completed&per_page=20"
    )
    response = subprocess.run(
        [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            f"repos/{repo}/{query}",
        ],
        capture_output=True,
        check=True,
        timeout=5,
        text=True,
    )
    data = json.loads(response.stdout)
    if not issues and isinstance(data, dict):
        data = data.get("workflow_runs")
    if not isinstance(data, list):
        return
    stamps = []
    for row in data[:20]:
        if not isinstance(row, dict) or "pull_request" in row:
            continue
        if not issues and row.get("conclusion") != "failure":
            continue
        try:
            stamp = _timestamp(row.get("updated_at"))
        except ValueError:
            continue
        if now - DAY < stamp <= now:
            stamps.append(stamp)
    if stamps:
        label = "open GitHub issues" if issues else "failed GitHub Actions runs"
        item = _signal(
            source, label + " updated in the past day.", len(stamps), max(stamps)
        )
        item["id"] += ":" + hashlib.sha256(repo.encode()).hexdigest()[:12]
        return item


def collect_signals(home: Path, config: dict, now: float) -> list[dict]:
    result = []
    readers = {
        "whatsapp_groups": _whatsapp,
        "whatsapp_dms": _whatsapp,
        "bridge_calls": _bridge,
        "bridge_sms": _bridge,
        "personal_dashboard": _dashboard,
    }
    for source, reader in readers.items():
        if config.get(source) is not True:
            continue
        try:
            item = reader(home, source, now)
            if item:
                result.append(item)
        except (
            OSError,
            KeyError,
            ValueError,
            TypeError,
            sqlite3.Error,
            RecursionError,
            subprocess.SubprocessError,
        ):
            continue
    repos = config.get("github_repos")
    if not isinstance(repos, list) or not 1 <= len(repos) <= 3:
        return result
    for repo in repos:
        if not isinstance(repo, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}", repo
        ):
            return result
    for repo in dict.fromkeys(r.lower() for r in repos):
        for source in ("github_issues", "github_ci"):
            if config.get(source) is True:
                try:
                    item = _github(repo, source, now)
                    if item:
                        result.append(item)
                except (
                    OSError,
                    ValueError,
                    RecursionError,
                    subprocess.SubprocessError,
                ):
                    continue
    return result
