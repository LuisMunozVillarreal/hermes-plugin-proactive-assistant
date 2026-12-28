import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from personal_signals import collect_signals

NOW = 1735689600


class Signals(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "profile"
        self.home.mkdir()

    def collect(self, **cfg):
        return collect_signals(self.home, cfg, NOW)

    def database(self, path, sql):
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path)
        try:
            db.executescript(sql)
        finally:
            db.close()

    def test_whatsapp_exact_independent_lists(self):
        folder = self.home / "whatsapp-digest"
        self.database(
            folder / "messages.sqlite3",
            """
            CREATE TABLE messages(chat_jid, timestamp_ms, text);
            INSERT INTO messages VALUES ('1@g.us',1735689599000,'PIN 123456'),
                ('12@g.us',1735689599000,'private'), ('1@g.us',1,''),
                ('2@s.whatsapp.net',1735689599000,'Alice'),
                ('2-1@s.whatsapp.net',1735689599000,'private');""",
        )
        groups = folder / "archived-groups.json"
        entry = dict(id="1@g.us", name="Alice", archived=True)
        groups.write_text(json.dumps(dict(archived_groups=[entry])))
        (folder / "tracked-dms.json").write_text(
            json.dumps(dict(tracked_dms=[dict(id="2@s.whatsapp.net", name="Alice")]))
        )
        self.assertEqual(self.collect(whatsapp_groups="true"), [])
        for flag in ("whatsapp_groups", "whatsapp_dms"):
            (item,) = self.collect(**{flag: True})
            self.assertEqual(set(item), {"source", "id", "text", "expires"})
            self.assertEqual(item["source"], flag)
            self.assertTrue(item["text"].startswith("1 "))
            self.assertNotRegex(str(item), "Alice|123456|@")
            self.assertEqual(item["expires"], NOW + 86399)
        for invalid in (
            [entry, entry],
            [dict(entry, archived=False)],
            [dict(entry, id="*")],
        ):
            groups.write_text(json.dumps(dict(archived_groups=invalid)))
            self.assertEqual(self.collect(whatsapp_groups=True), [])

    def test_archive_events_with_active_scope(self):
        root = self.home / "whatsapp-digest"
        self.database(
            root / "messages.sqlite3",
            """CREATE TABLE messages(chat_jid, timestamp_ms, text);
        INSERT INTO messages VALUES ('2@lid',1735689599000,'Interview Thursday at 16:00'),
        ('2@lid',1735689598000,'verification code 123456'),('1@lid',1735689599000,'Meet on Saturday');""",
        )
        (root / "config.json").write_text(
            json.dumps(dict(dm_allowlist_path=str(root / "tracked-dms-browser.json")))
        )
        (root / "tracked-dms-browser.json").write_text(
            json.dumps(dict(tracked_dms=[dict(id="2@lid", name="A")]))
        )
        rows = self.collect(whatsapp_dms=True)
        self.assertIn("Interview Thursday", str(rows))
        self.assertNotRegex(str(rows), "123456|Saturday")

    def test_bridge_production_only(self):
        path = self.home.parent / "services/call-log-receiver/state/archive.sqlite"
        self.database(
            path,
            """
            CREATE TABLE metadata(key,value);
            INSERT INTO metadata VALUES('environment','production');
            CREATE TABLE records(category, ambiguity, content);
            INSERT INTO records VALUES
              ('calls',0,json_object('category','calls','timestamp',1735689599000,'direction','missed')),
              ('sms',0,json_object('category','sms','timestamp',1735689599000,'direction','incoming','read',json('false'),'body','OTP 123456')),
              ('sms',0,json_object('category','sms','timestamp',1735689599000,'direction','outgoing','read',json('false')));
        """,
        )
        cfg = dict(bridge_calls=True, bridge_sms=True)
        items = self.collect(**cfg)
        self.assertEqual({i["source"] for i in items}, set(cfg))
        self.assertTrue(all(i["text"].startswith("1 ") for i in items))
        self.assertNotIn("123456", str(items))
        self.database(path, "UPDATE metadata SET value='sandbox';")
        self.assertEqual(self.collect(**cfg), [])

    def test_dashboard_due_and_fresh_only(self):
        path = self.home / "state/career-dashboard.json"
        path.parent.mkdir()
        data = dict(
            updated_at="2025-01-01T00:00:00Z",
            applications=[
                dict(active=True, due="2025-01-01", company="Private"),
                dict(active=False, due="2025-01-01"),
            ],
            recruiter_follow_ups=[
                dict(requires_action=True, due="2024-12-31", name="Private")
            ],
        )
        path.write_text(json.dumps(data))
        (item,) = self.collect(personal_dashboard=True)
        self.assertNotIn("Private", str(item))
        self.assertIn("1 application", item["text"])
        self.assertIn("1 recruiter", item["text"])
        data["updated_at"] = "2024-01-01T00:00:00Z"
        path.write_text(json.dumps(data))
        self.assertEqual(self.collect(personal_dashboard=True), [])

    @patch("personal_signals.subprocess.run")
    def test_github_exact_repository_gets(self, run):
        cfg = dict(github_issues=True, github_ci=True, github_repos=["org/repo"])
        self.assertEqual(self.collect(**dict(cfg, github_repos=["org/.."])), [])
        run.assert_not_called()
        stamp = "2024-12-31T23:59:59Z"
        responses = [
            [
                dict(updated_at=stamp, title="Private"),
                dict(updated_at=stamp, pull_request={}),
            ],
            dict(
                workflow_runs=[
                    dict(updated_at=stamp, conclusion="failure", name="Private"),
                    dict(updated_at=stamp, conclusion="success"),
                ]
            ),
        ]
        run.side_effect = [
            type("Result", (), dict(stdout=json.dumps(x))) for x in responses
        ]
        items = self.collect(**cfg)
        self.assertEqual({i["source"] for i in items}, {"github_issues", "github_ci"})
        self.assertNotIn("Private", str(items))
        self.assertTrue(all(i["text"].startswith("1 ") for i in items))
        for call in run.call_args_list:
            self.assertIn("GET", call.args[0])
            self.assertIn("repos/org/repo/", call.args[0][-1])
