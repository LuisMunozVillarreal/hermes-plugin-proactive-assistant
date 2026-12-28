"""Private evidence index. Retain dated commitments and project decisions by scope."""

import hashlib, json, re, collections
from concurrent.futures import ThreadPoolExecutor
from engine import ledger

DAY = 86400
SECRET = re.compile(
    r"(?i)password|passcode|verification code|one.time (?:code|password)|access token|api[_ -]?key|contraseña|código de acceso|\bOTP\b|\bBearer\s"
)


def clean(text):
    if SECRET.search(text):
        return ""
    return re.sub(
        r"https?://\S+|\S+@\S+|(?:\+?\d[ -]?){9,}|/home/\S+|\b[\w-]{36,}\b",
        "…",
        " ".join(text.split()),
    )[:1100]


def mail_summary(text):
    title, *parts = text.split(" | ")
    cues = r"(?i)cancelled|rescheduled|cut[ -]?off|flight details|departs:|delivery time|reserved order|deadline"
    snippets = []
    for part in parts:
        hit = re.search(cues, part)
        if hit:
            start = max(0, hit.start() - 60)
            snippets.append(
                part[start : start + 200].split("Delivery address:")[0].split(" Mr ")[0]
            )
    if not snippets:
        return text
    key = next(
        (
            p
            for p in snippets
            if re.search("reserved order|delivery time|flight details", p, re.I)
        ),
        snippets[-1],
    )
    return " | ".join(
        [title[:100], snippets[0]] + ([key] if key != snippets[0] else [])
    )


def update(home, cfg, now, items):
    scope = hashlib.sha256(
        json.dumps(
            {k: v for k, v in cfg.items() if not k.startswith("_")}, sort_keys=True
        ).encode()
    ).hexdigest()
    with ledger(home) as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "CREATE TABLE IF NOT EXISTS context(id TEXT PRIMARY KEY,scope TEXT,source TEXT,body TEXT,seen REAL,expires REAL)"
        )
        c.execute("delete from context where scope!=? or expires<=?", (scope, now))
        c.execute(
            "CREATE TABLE IF NOT EXISTS projects(source TEXT PRIMARY KEY,anchor TEXT,summary TEXT)"
        )
        c.execute("DELETE FROM projects WHERE anchor NOT IN (SELECT id FROM context)")
        fresh = []
        # Never resurrect a superseded booking after a fresh mailbox snapshot.
        for family in ("gmail", "calendar"):
            if any(i["source"] == family for i in items):
                c.execute("DELETE FROM context WHERE source=?", (family,))
        for i in items:
            source = i["source"]
            text = clean(mail_summary(i["text"]) if source == "gmail" else i["text"])
            chat = source.startswith("chat-")
            if not text:
                continue
            # Only keep project history and dated evidence. Recheck volatile sources
            # (notably archived group permissions) on every pass.
            if (
                chat
                or i.get("expires")
                and source.startswith(
                    ("travel", "gmail", "calendar", "mail", "booking", "order")
                )
            ):
                expires = i.get("expires", now + 45 * DAY)
                if expires <= now:
                    continue
                c.execute(
                    """insert into context values(?,?,?,?,?,?) on conflict(id) do update set
                body=excluded.body,seen=excluded.seen,expires=excluded.expires where body!=excluded.body or expires!=excluded.expires and excluded.source not like 'chat-%'""",
                    (i["id"], scope, source, text, now, expires),
                )
            fresh.append(dict(id=i["id"], source=source, text=text))
        c.execute(
            "delete from context where id in (select id from context where source like 'chat-%' order by seen desc limit -1 offset 600)"
        )
        saved = c.execute(
            "select id,source,body as text from context order by seen desc,rowid desc"
        ).fetchall()
        notes = {
            r[0]: dict(
                source=r[0],
                id="project:" + r[0],
                text="assistant: project inference only: " + r[1],
            )
            for r in c.execute("SELECT source,summary FROM projects")
        }
        c.commit()
    groups = collections.defaultdict(list)
    seen = set()
    for row in fresh + list(map(dict, saved)):
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        src = row["source"]
        groups["chat" if src.startswith("chat-") else src].append(row)
    if groups.get("gmail"):
        groups["gmail"].sort(
            key=lambda row: not re.search(
                r"cancelled|rescheduled|cut[ -]?off|flight details|departs:|delivery time|deadline",
                row["text"],
                re.I,
            )
        )
    if groups.get("chat"):
        threads = collections.defaultdict(list)
        for row in groups["chat"]:
            threads[row["source"]].append(row)
        # Pair each need with its project's latest reply, including decisions
        # that rolled out of the chat sample since the last collection.
        paired = []
        for source, thread in threads.items():
            for prefix in ("user:", "assistant:"):
                match = next((i for i in thread if i["text"].startswith(prefix)), None)
                if match:
                    paired.append(match)
            if source in notes:
                paired.append(notes[source])
        groups["chat"] = paired + [i for i in groups["chat"] if i not in paired]
    # Interleave source families, allowing more space for multi-turn projects.
    result = []
    for n in range(12):
        for src, rows in groups.items():
            step = 4 if src == "chat" else 3 if src == "gmail" else 1
            result.extend(rows[n * step : (n + 1) * step])
    return result[:80]


def remember(home, now, notes, presented):
    if not isinstance(notes, list) or not notes:
        return
    eligible = {
        r["id"]: r["source"]
        for r in presented
        if r["source"].startswith("chat-") and r["text"].startswith("user:")
    }
    with ledger(home) as c:
        for note in notes[:4]:
            if not isinstance(note, dict) or not all(
                isinstance(note.get(k), str)
                for k in ("id", "goal", "constraint", "state")
            ):
                continue
            anchor = note["id"]
            source = eligible.get(anchor)
            if not source or note["state"] not in ("open", "paused", "resolved"):
                continue
            summary = clean(
                f"{note['state']}: {note['goal'][:110]}; {note['constraint'][:100]}"
            )
            if summary:
                c.execute(
                    "INSERT OR REPLACE INTO projects SELECT source,id,? FROM context WHERE id=? AND source=? AND expires>?",
                    (summary, anchor, source, now),
                )


def collect(home, cfg, now):
    from initiative_sources import collect as basic, _chat
    from commitment_mail import collect_mail
    from personal_signals import collect_signals

    light = dict(cfg, gmail=False, calendar=False, chat_ids=[], discord_guild_id=None)
    with ThreadPoolExecutor(2) as pool:
        mail = pool.submit(collect_mail, home, cfg, now)
        signals = pool.submit(collect_signals, home, cfg, now)
        records = _chat(home / "state.db", cfg, now, limit=80)[::-1] + basic(
            home, light, now
        )
        return update(home, cfg, now, mail.result() + records + signals.result())
