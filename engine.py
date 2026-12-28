"""Private per-profile ledger and deterministic delivery policy."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

HOURS = (8, 10, 13, 16, 19, 21)
USAGE = "status | pause | resume | use N | dismiss N | later N | ignore N | resolve N"


def folder(home):
    return home / "plugin-data" / "hermes-plugin-proactive-assistant"


def settings(home):
    return json.loads((folder(home) / "config.json").read_text(encoding="utf-8"))


@contextmanager
def ledger(home):
    path = folder(home)
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    db = path / "history.sqlite3"
    with closing(sqlite3.connect(db, timeout=10, isolation_level=None)) as c:
        os.chmod(db, 0o600)
        c.row_factory = sqlite3.Row
        c.executescript("""
  CREATE TABLE IF NOT EXISTS runs(day TEXT, hour INTEGER, digest TEXT, state TEXT, PRIMARY KEY(day,hour));
  CREATE TABLE IF NOT EXISTS ideas(id INTEGER PRIMARY KEY, day TEXT, ts REAL, topic TEXT, text TEXT, evidence TEXT, receipt TEXT, feedback TEXT DEFAULT '', due REAL);
  CREATE TABLE IF NOT EXISTS decisions(day TEXT, hour INTEGER, position INTEGER, reason TEXT, PRIMARY KEY(day,hour,position));
  CREATE TABLE IF NOT EXISTS flags(name TEXT PRIMARY KEY);
  """)
        yield c


def command(home, raw, now=None):
    words = raw.strip().split() or ["status"]
    op = words[0]
    with ledger(home) as c:
        if words == ["status"]:
            paused = c.execute("select 1 from flags").fetchone()
            recent = c.execute(
                "select day,hour,state from runs order by day desc,hour desc limit 1"
            ).fetchone()
            rows = c.execute(
                "select id,receipt,feedback from ideas order by id desc limit 5"
            )
            lines = [
                "Paused" if paused else "Not paused",
                "Last review: " + (" ".join(map(str, recent)) if recent else "none"),
            ]
            return "\n".join(
                lines
                + [
                    f"#{i}: {feedback or ('sent' if receipt else 'unconfirmed')}"
                    for i, receipt, feedback in rows
                ]
            )
        if len(words) == 1 and op in ("pause", "resume"):
            c.execute(
                "insert or ignore into flags values('pause')"
                if op == "pause"
                else "delete from flags"
            )
            return "Paused" if op == "pause" else "Resumed"
        if (
            len(words) != 2
            or op not in ("use", "dismiss", "ignore", "later", "resolve")
            or not re.fullmatch("[1-9][0-9]{0,12}", words[1])
        ):
            return USAGE
        due = (time.time() if now is None else now) + 86400 if op == "later" else None
        n = c.execute(
            "update ideas set feedback=?,due=? where id=? and (receipt is null)=?",
            (op, due, int(words[1]), op == "resolve"),
        ).rowcount
        return f"#{words[1]}: {op}" if n else "No matching suggestion."


def deliver(target, text):
    result = subprocess.run(
        ["hermes", "send", "--to", target, "--json", "--file", "-"],
        input=text,
        text=True,
        capture_output=True,
        timeout=45,
    )
    if result.returncode:
        return None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("success") is not True
        or data.get("skipped")
        or data.get("error")
    ):
        return None
    receipt = str(data.get("message_id", ""))
    return receipt if re.fullmatch("[1-9][0-9]*", receipt) else None


def valid(text):
    return (
        isinstance(text, str)
        and 0 < len(text.strip()) <= 1600
        and not re.search(r"MEDIA:|@everyone|@here|<@|\[SILENT\]", text, re.I)
    )


def blocked(c, day, now):
    return (
        c.execute("select 1 from flags").fetchone()
        or c.execute(
            "select 1 from ideas where receipt is null and feedback='' "
        ).fetchone()
        or c.execute("select count(*) from ideas where day=?", (day,)).fetchone()[0]
        >= 3
        or c.execute("select 1 from ideas where ts>?", (now - 5400,)).fetchone()
    )


def tick(home, cfg, now, collect, suggest, send=deliver):
    if cfg.get("enabled") is not True:
        return
    target = cfg["target"]
    if not re.fullmatch(r"discord:[1-9][0-9]*", target):
        raise ValueError("Explicit Discord channel required")
    dt = datetime.fromtimestamp(now, ZoneInfo(cfg["timezone"]))
    slot = (dt.date().isoformat(), dt.hour)
    day = slot[0]
    if dt.hour not in HOURS or now >= cfg.get("trial_until", float("inf")):
        return
    with ledger(home) as c:
        c.execute("BEGIN IMMEDIATE")
        if (
            blocked(c, day, now)
            or not c.execute(
                "insert or ignore into runs values(?,?,'','started')", slot
            ).rowcount
        ):
            return
        c.commit()

        def state(value):
            c.execute("update runs set state=? where day=? and hour=?", (value, *slot))

        if cfg.get("project_context") and dt.hour not in (8, 13, 19):
            collect(home, cfg, now)
            return state("collected")
        snooze = c.execute(
            "select * from ideas where due<=? order by due limit 1", (now,)
        ).fetchone()
        if snooze:
            topic, text, refs = (snooze[k] for k in ("topic", "text", "evidence"))
        else:
            context = collect(home, cfg, now)
            if not context:
                return state("no context")
            digest = hashlib.sha256(
                json.dumps(
                    [row for row in context if not row["id"].startswith("project:")],
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode()
            ).hexdigest()
            research = dt.hour == 13 and bool(
                cfg.get("research_queries")
                or (cfg.get("research_feeds") and cfg.get("research_topics"))
            )
            if (
                not research
                and c.execute(
                    "select 1 from runs where digest=? and state in ('sent','quiet','duplicate')",
                    (digest,),
                ).fetchone()
            ):
                return state("unchanged")
            c.execute(
                "update runs set digest=? where day=? and hour=?",
                ("" if research else digest, *slot),
            )
            history = [
                dict(r)
                for r in c.execute(
                    "select topic,feedback,substr(text,1,300) as text from ideas order by id desc limit 16"
                )
            ]
            decisions = []
            try:
                idea = suggest(
                    context,
                    history,
                    research,
                    dict(cfg, _decisions=decisions, _home=home, _now=now),
                )
            except Exception:
                state("review failed")
                raise
            c.executemany(
                "insert into decisions values(?,?,?,?)",
                [(*slot, n, reason) for n, reason in enumerate(decisions, 1)],
            )
            if idea is None:
                if decisions == ["no_candidates"]:
                    return state("no candidates")
                return state("quiet")
            topic, text, ids = idea["topic"], idea["text"], idea["evidence"]
            if (
                not isinstance(ids, list)
                or not ids
                or not set(ids) <= {r["id"] for r in context}
                or not re.fullmatch("[a-z0-9_-]{1,100}", topic)
            ):
                raise ValueError("Invalid evidence or topic")
            refs = json.dumps(ids)
            if c.execute(
                "select 1 from ideas where (topic=? or text=?) and (ts>? or feedback='dismiss')",
                (topic, text, now - 7 * 86400),
            ).fetchone():
                return state("duplicate")
        if not valid(text):
            raise ValueError("Unsafe notification")
        c.execute("BEGIN IMMEDIATE")
        if blocked(c, day, now) or time.time() >= cfg.get("trial_until", float("inf")):
            state("held")
            return c.commit()
        if (
            snooze
            and not c.execute(
                "update ideas set due=null where id=? and due<=?", (snooze["id"], now)
            ).rowcount
        ):
            state("cancelled")
            return c.commit()
        n = c.execute(
            "insert into ideas(day,ts,topic,text,evidence) values(?,?,?,?,?)",
            (day, now, topic, text, refs),
        ).lastrowid
        state("unconfirmed")
        c.commit()
        receipt = send(
            target,
            f"{text.strip()}\n\nProactive Assistant #{n} · /ideas use {n} | later {n} | dismiss {n} | ignore {n}",
        )
        if not receipt:
            raise RuntimeError(
                f"No delivery receipt for #{n}. Check the channel before resolving."
            )
        c.execute("update ideas set receipt=? where id=?", (receipt, n))
        state("sent")
