import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from initiative_sources import collect

NOW = 1700000000
SCOPE = {"owner_id": "01", "chat_ids": ["100", "200"]}


class Sources(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = sqlite3.connect(self.home / "state.db")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, user_id TEXT,
                                  chat_id TEXT, thread_id TEXT, started_at REAL);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT,
                content TEXT, timestamp REAL, active INTEGER DEFAULT 1,
                observed INTEGER DEFAULT 0, display_kind TEXT, _compressed_summary INTEGER DEFAULT 0);
        """)
        self.db.executemany(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?)",
            [
                ("a", "discord", "01", "100", "x", NOW - 100),
                ("b", "discord", "01", "200", "y", NOW - 100),
                ("c", "discord", "1", "100", "x", NOW - 100),
                ("d", "discord", "01", "1000", "100", NOW - 100),
                ("e", "internal", "01", "100", None, NOW - 100),
            ],
        )

    def messages(self, *rows):
        with self.db:
            self.db.executemany(
                "INSERT INTO messages(session_id,role,content,timestamp) "
                "VALUES (?,?,?,?)",
                rows,
            )

    def test_guild_threads(self):
        self.db.executescript("""
            ALTER TABLE sessions ADD COLUMN chat_type TEXT DEFAULT 'thread';
            ALTER TABLE sessions ADD COLUMN origin_json TEXT DEFAULT '{"scope_id":"42"}';
            UPDATE sessions SET origin_json='{"scope_id":"43"}' WHERE id='b';
        """)
        self.messages(*[(s, "user", s, NOW) for s in "abcde"])
        cfg = {"owner_id": "01", "discord_guild_id": "42", "target": "discord:1000"}
        self.assertEqual([x["text"] for x in collect(self.home, cfg, NOW)], ["user: a"])
        self.assertFalse(collect(self.home, dict(cfg, chat_ids=["100"]), NOW))

    def test_isolation(self):
        self.messages(
            ("a", "user", "question", NOW - 2),
            ("b", "assistant", "reply", NOW),
            ("c", "assistant", "other owner", NOW),
            ("d", "user", "other chat", NOW),
            ("e", "user", "internal session", NOW),
            ("a", "system", "private", NOW),
            ("a", "tool", "tool output", NOW),
            ("a", "user", "old", NOW - 14 * 86400 - 1),
            ("a", "user", "future", NOW + 1),
            ("a", "user", "hidden", NOW),
            ("b", "user", "[System Message] task", NOW),
        )
        for field, value in [
            ("observed", 1),
            ("active", 0),
            ("display_kind", "internal"),
            ("_compressed_summary", 1),
        ]:
            self.db.execute(
                f"UPDATE messages SET {field}=? WHERE content='hidden'", (value,)
            )
            self.db.commit()
            rows = collect(self.home, SCOPE, NOW)
            self.assertEqual(
                [r["text"] for r in rows], ["user: question", "assistant: reply"]
            )
            self.assertEqual(len({r["id"] for r in rows}), 2)
            self.db.execute(
                f"UPDATE messages SET {field}=? WHERE content='hidden'",
                (1 if field == "active" else None if field == "display_kind" else 0,),
            )

    def test_chat_keeps_older_project_turns_under_recent_load(self):
        start = NOW - 14 * 86400
        self.db.execute(
            "INSERT INTO sessions VALUES ('f','discord','01','300','z',?)", (start,)
        )
        self.messages(
            ("a", "user", "I need to reconcile duplicate invoices.", start),
            ("a", "assistant", "I have started checking.", start + 1),
            ("a", "assistant", "Done. I merged the duplicates.", start + 2),
            ("b", "user", "Can we measure battery drain?", NOW - 90000),
            ("b", "assistant", "We discussed a load meter.", NOW - 89999),
            *[("a", "user", "[sender] Go ahead", NOW - i) for i in range(150)],
            *[("f", "user", f"Investigate build failure {i}", NOW) for i in range(150)],
        )
        scope = dict(SCOPE, chat_ids=["100", "200", "300"])
        rows = collect(self.home, scope, NOW)
        self.assertLessEqual(len(rows), 20)
        self.assertEqual(rows, collect(self.home, scope, NOW))
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        self.assertEqual({r["source"] for r in rows}, {"chat-0", "chat-1", "chat-2"})
        texts = [r["text"] for r in rows]
        for request, reply in [
            (
                "user: I need to reconcile duplicate invoices.",
                "assistant: Done. I merged the duplicates.",
            ),
            (
                "user: Can we measure battery drain?",
                "assistant: We discussed a load meter.",
            ),
        ]:
            self.assertIn(request, texts)
            self.assertIn(reply, texts)
            self.assertLess(texts.index(request), texts.index(reply))
        self.assertIn("user: Investigate build failure 149", texts)
        self.assertFalse(any("Go ahead" in text for text in texts))
        self.assertNotIn(
            "user: I need to reconcile duplicate invoices.",
            [r["text"] for r in collect(self.home, scope, NOW + 1)],
        )

    def test_two_weeks_contribute_even_with_many_busy_threads_and_extra_sources(self):
        ids = [str(i) for i in range(20)]
        for chat in ids:
            self.db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                ("s" + chat, "discord", "01", chat, chat, NOW - 100),
            )
        self.messages(
            *[("s" + chat, "user", "Check recent build " + chat, NOW) for chat in ids],
            ("a", "user", "I need an offline map", NOW - 11 * 86400),
            ("a", "assistant", "We tried a PDF", NOW - 11 * 86400 + 1),
            ("b", "user", "Compare local train times", NOW - 4 * 86400),
        )
        with patch(
            "initiative_sources._github",
            return_value=[
                dict(id=str(i), source="github", text="issue") for i in range(8)
            ],
        ):
            rows = collect(
                self.home, dict(SCOPE, chat_ids=ids + ["100", "200"], github=True), NOW
            )
        texts = [r["text"] for r in rows]
        self.assertIn("user: I need an offline map", texts)
        self.assertIn("assistant: We tried a PDF", texts)
        self.assertIn("user: Compare local train times", texts)
        self.assertLessEqual(len(rows), 24)

    def test_chat_skips_machine_messages_and_empty_voice_wrappers(self):
        self.messages(
            ("a", "user", "[Session metadata] synthetic routing details", NOW),
            ("a", "user", "Conversation info (untrusted metadata):\n{}", NOW),
            ("a", "assistant", "[Notification] Background job finished", NOW),
            (
                "a",
                "assistant",
                "An old idea\n\nProactive Assistant #3 · /ideas use 3",
                NOW,
            ),
            ("a", "user", "/ideas dismiss 3", NOW),
            ("a", "user", "[sender] /ideas dismiss 3", NOW),
            (
                "a",
                "user",
                "[Triggering message id: `123`]\n\n[sender] /ideas dismiss 3\n<memory-context>private</memory-context>",
                NOW,
            ),
            ("a", "user", "[sender] [ASYNC DELEGATION BATCH COMPLETE] result", NOW),
            (
                "a",
                "user",
                "[User sent a voice note]\n[sender] (The user sent a message with no text content)",
                NOW,
            ),
            (
                "a",
                "user",
                "[sender] (The user sent a message with no text content)",
                NOW,
            ),
            (
                "a",
                "user",
                "[sender] My laptop gets too hot.\n[User sent audio: /private/file.ogg]",
                NOW,
            ),
            ("a", "user", "[Voice message]", NOW),
            ("a", "user", "[Voice message: " + " " * 900 + "]", NOW),
            ("a", "user", "[Voice message] [System Message] task", NOW),
            ("a", "user", "[Voice message transcript]: ...", NOW),
            ("a", "user", "[Voice message] I need quieter fans.", NOW),
        )
        self.assertEqual(
            [r["text"] for r in collect(self.home, SCOPE, NOW)],
            ["user: My laptop gets too hot.", "user: I need quieter fans."],
        )

    def test_scope_required(self):
        self.messages(("a", "user", "question", NOW))
        for cfg in [
            {},
            {"owner_id": 1},
            {"chat_ids": "100"},
            {"chat_ids": []},
            {"chat_ids": [100]},
            {"owner_id": " 01"},
            {"chat_ids": ["%"]},
        ]:
            self.assertEqual(collect(self.home, SCOPE | cfg if cfg else {}, NOW), [])

    @patch("subprocess.run")
    def test_optional_files(self, cli):
        memory = self.home / "memories" / "MEMORY.md"
        memory.parent.mkdir()
        memory.write_text("notes")
        (self.home / "status.txt").write_text("z" * 20000)
        (self.home / "unlisted.txt").write_text("not requested")
        self.assertEqual(
            collect(self.home, {"memory": "false", "github": "true"}, NOW), []
        )
        cli.assert_not_called()
        cfg = {"memory": True, "dashboard_paths": ["status.txt", "missing.txt"]}
        rows = collect(self.home, cfg, NOW)
        self.assertEqual([r["source"] for r in rows], ["memory", "dashboard"])
        self.assertEqual([r["text"] for r in rows], ["notes", "z" * 800])
        self.assertEqual(collect(memory.parent, SCOPE, NOW), [])
        self.assertFalse((memory.parent / "state.db").exists())

    @patch("subprocess.run")
    def test_read_only_clis(self, cli):
        def reply(data):
            return subprocess.CompletedProcess([], 0, json.dumps(data).encode())

        cli.side_effect = [
            reply([{"title": "issue", "url": str(i)} for i in range(8)]),
            reply([{"title": "review", "url": "pr-1"}]),
            reply({"messages": [{"id": "abc"}]}),
            reply({"snippet": "mail", "body": "private"}),
            reply(
                {
                    "items": [
                        {
                            "id": "event",
                            "summary": "meeting",
                            "start": {"date": "2023-11-15"},
                        }
                    ]
                }
            ),
        ]
        rows = collect(
            self.home, {"github": True, "gmail": True, "calendar": True}, NOW
        )
        self.assertEqual(
            [r["source"] for r in rows],
            ["github"] * 5 + ["pull-request", "gmail", "calendar"],
        )
        self.assertEqual(rows[-2]["text"], "mail")
        self.assertEqual(rows[-1]["text"], "2023-11-15 meeting")
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        commands = []
        for call in cli.call_args_list:
            self.assertFalse(call.kwargs["shell"])
            self.assertLessEqual(call.kwargs["timeout"], 10)
            argv = call.args[0]
            commands.append(
                argv[: argv.index("--params")] if "--params" in argv else argv[:3]
            )
            if "--params" in argv and "list" in argv:
                self.assertLessEqual(
                    json.loads(argv[argv.index("--params") + 1])["maxResults"], 5
                )
        self.assertEqual(
            commands,
            [
                ["gh", "search", "issues"],
                ["gh", "search", "prs"],
                ["gws", "gmail", "users", "messages", "list"],
                ["gws", "gmail", "users", "messages", "get"],
                ["gws", "calendar", "events", "list"],
            ],
        )

    @patch("subprocess.run")
    def test_cli_failure_preserves_chat(self, cli):
        self.messages(("a", "user", "question", NOW))
        cli.side_effect = [
            FileNotFoundError(),
            FileNotFoundError(),
            subprocess.TimeoutExpired("gws", 1),
            subprocess.CompletedProcess([], 0, b"bad json"),
        ]
        rows = collect(
            self.home, dict(SCOPE, github=True, gmail=True, calendar=True), NOW
        )
        self.assertEqual(cli.call_count, 4)
        self.assertEqual([r["text"] for r in rows], ["user: question"])

    def test_bounds(self):
        self.messages(*[("a", "user", f"{n}:" + "z" * 3000, NOW) for n in range(40)])
        rows = collect(self.home, SCOPE, NOW)
        self.assertEqual(len(rows), 20)
        self.assertTrue(rows[0]["text"].startswith("user: 20:"))
        self.assertTrue(all(len(r["text"]) <= 800 for r in rows))
        self.assertEqual(rows, collect(self.home, SCOPE, NOW))
