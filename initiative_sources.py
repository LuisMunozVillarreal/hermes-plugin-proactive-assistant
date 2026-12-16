"""Read bounded context. Treat all returned text as untrusted data."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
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


def _chat(path, config, now):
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
            sql = f"""
                SELECT m.id, m.role, substr(m.content,1,?), s.chat_id
                FROM messages m JOIN sessions s ON s.id=m.session_id
                WHERE s.user_id COLLATE BINARY = ? AND {scope}
                  AND lower(s.source)='discord'
                  AND m.timestamp BETWEEN ? AND ? AND m.role IN ('user','assistant')
                  AND typeof(m.content)='text' {extra}
                ORDER BY m.timestamp DESC, m.id DESC LIMIT 80
            """
            items = []
            for mid, role, text, chat in db.execute(
                sql, (_LIMIT, owner, *params, now - _DAY, now)
            ):
                text = text.strip()
                if text and not text.lower().startswith(_INTERNAL):
                    label = (
                        chats.index(chat)
                        if guild is None
                        else hashlib.sha256(chat.encode()).hexdigest()[:12]
                    )
                    items.append(_item(f"chat-{label}", str(mid), f"{role}: {text}"))
                    if len(items) == 20:
                        break
            return items[::-1]
    except (sqlite3.Error, OSError, ValueError):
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


def _github():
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
    items = _chat(home / "state.db", config, now)
    if config.get("memory") is True:
        items.extend(_snapshot(home / "memories" / "MEMORY.md", "memory"))
    paths = config.get("dashboard_paths")
    if isinstance(paths, list):
        for name in paths[:4]:
            if isinstance(name, str) and name.strip():
                items.extend(_snapshot(home / name, "dashboard"))
    if config.get("github") is True:
        items.extend(_github())
    if config.get("gmail") is True:
        items.extend(_gmail(now))
    if config.get("calendar") is True:
        items.extend(_calendar(now))
    # Preserve room for every enabled source even after a busy day in chat.
    if len(items) > 24:
        groups = {}
        for item in items:
            groups.setdefault(item["source"], []).append(item)
        return [
            group[-i]
            for i in range(1, 25)
            for group in groups.values()
            if len(group) >= i
        ][:24]
    return items
