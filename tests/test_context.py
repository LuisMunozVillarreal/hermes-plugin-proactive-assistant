import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from initiative_sources import collect

NOW = 1700000000


class Context(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)

    @patch("initiative_sources._json")
    def test_workspace_and_repository_reads(self, fetch):
        fetch.side_effect = [
            [{"url": "pr-1", "title": "Fix imports"}],
            {
                "items": [
                    {
                        "id": "m",
                        "subject": "Workshop",
                        "snippet": "registration",
                        "body": "private",
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": "e",
                        "start": "2023-11-16",
                        "summary": "Talk",
                        "description": "secret",
                    }
                ]
            },
            {},
        ]
        cfg = dict(
            gmail=True,
            calendar=True,
            google_workspace=True,
            github=True,
            github_owner="example",
        )
        rows = collect(self.home, cfg, NOW)
        self.assertEqual(
            [r["text"] for r in rows],
            ["Fix imports pr-1", "Workshop: registration", "2023-11-16 Talk"],
        )
        commands = [c.args[0] for c in fetch.call_args_list]
        self.assertIn("--owner=example", commands[0])
        self.assertEqual(commands[1][2:4], ["gmail", "search"])
        self.assertEqual(commands[2][2:4], ["calendar", "list"])

    def test_dashboard_freshness_and_private_fields(self):
        target = self.home / "dashboard.json"
        data = {
            "updated_at": "2023-11-10T12:00:00Z",
            "applications": [
                {
                    "active": True,
                    "company": "Example",
                    "stage": "interview",
                    "email": "private",
                },
                {"active": False, "company": "Closed"},
            ],
        }
        target.write_text(json.dumps(data))
        cfg = {"dashboard_paths": ["dashboard.json"]}
        results = collect(self.home, cfg, NOW)
        self.assertIn("Example", results[0]["text"])
        self.assertNotIn("Closed", results[0]["text"])
        self.assertNotIn("private", results[0]["text"])
        self.assertEqual(collect(self.home, cfg, NOW + 14 * 86400), [])

    @patch("initiative_sources._chat")
    @patch("initiative_sources._memories")
    @patch("initiative_sources._github")
    def test_busy_threads_keep_needs_and_prior_answers(self, github, memory, chat):
        chat.return_value = [
            dict(
                id=str(i),
                source=f"chat-{i//2}",
                text="assistant: done" if i % 2 else "user: need",
            )
            for i in range(20)
        ]
        github.return_value = [
            dict(id=f"pr-{i}", source="pull-request", text="open") for i in range(5)
        ]
        memory.return_value = [
            dict(id=f"mem-{i}", source="memory", text="preference") for i in range(4)
        ]
        rows = collect(self.home, {"mnemosyne": True, "github": True}, NOW)
        self.assertLessEqual(len(rows), 24)
        self.assertGreaterEqual(sum(r["source"] == "memory" for r in rows), 3)
        self.assertIn("pull-request", {r["source"] for r in rows})
        self.assertEqual(
            {r["source"] for r in rows if r["text"].startswith("user:")},
            {r["source"] for r in rows if r["text"].startswith("assistant:")},
        )

    def test_global_unexpired_stated_memory_only(self):
        path = self.home / "mnemosyne/data/mnemosyne.db"
        path.parent.mkdir(parents=True)
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        with db:
            db.executescript(
                """CREATE TABLE working_memory(id, content, scope, veracity, timestamp, valid_until, superseded_by, corrected_by);
            INSERT INTO working_memory VALUES(1,'old','global','stated','2023-11-10','2023-11-12',NULL,NULL),
            (2,'private','session','stated','2023-11-11',NULL,NULL,NULL),
            (3,'unconfirmed','global','unknown','2023-11-12',NULL,NULL,NULL),
            (4,'replaced','global','stated','2023-11-12',NULL,'new',NULL),
            (5,'I prefer cycling','global','stated','2023-11-12',NULL,NULL,NULL);"""
            )
        self.assertEqual(collect(self.home, {}, NOW), [])
        items = collect(self.home, {"mnemosyne": True}, NOW)
        self.assertEqual([i["text"] for i in items], ["I prefer cycling"])
