"""Exercise the actual scheduler boundary with no accounts, network or live sends."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

import engine
import initiative_model
import initiative_sources

ROOT = Path(__file__).resolve().parents[1]


class Flow(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.cfg = dict(
            enabled=True,
            owner_id="1",
            chat_ids=["11", "22"],
            target="discord:99",
            timezone="UTC",
        )
        self.now = datetime(2026, 3, 2, 13, tzinfo=timezone.utc).timestamp()
        db = sqlite3.connect(self.home / "state.db")
        self.addCleanup(db.close)
        db.executescript("""
            create table sessions(id, user_id, chat_id, source);
            insert into sessions values('a','1','11','discord'),('b','1','22','discord');
            create table messages(id integer primary key,session_id,role,content,timestamp);
        """)
        db.executemany(
            "insert into messages(session_id,role,content,timestamp) values(?,?,?,?)",
            [
                ("a", "user", "I need an inventory.", self.now - 1),
                ("b", "user", "My barcode tool exports CSV.", self.now),
            ],
        )
        db.commit()

    def test_research_without_feeds_still_reviews_new_chat(self):
        context = initiative_sources.collect(self.home, self.cfg, self.now)
        self.assertEqual(len({r["source"] for r in context}), 2)
        result = dict(
            topic="scanner",
            kind="connection",
            action="Import the scanner CSV",
            text="Import the scanner CSV to avoid typing inventory by hand.",
            evidence=[r["id"] for r in context],
        )
        with patch.object(
            initiative_model,
            "_judge",
            return_value={"candidates": [dict(result, publish=True)]},
        ) as judge, patch.object(
            engine.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                [], 0, '{"success":true,"message_id":"12345"}'
            ),
        ) as transport:
            for hour in (0, 0, 3):
                engine.tick(
                    self.home,
                    self.cfg,
                    self.now + hour * 3600,
                    initiative_sources.collect,
                    initiative_model.suggest,
                )
            judge.assert_called_once()
            transport.assert_called_once()
            self.assertIn("Import the scanner CSV", transport.call_args.kwargs["input"])
            self.assertIn("#1: sent", engine.command(self.home, "status"))

    def test_recruiter_preview_cannot_turn_work_history_into_a_vacancy(self):
        rows = [
            dict(
                id="g",
                source="gmail",
                text=(
                    "Lead Designer role: I'm on the talent team at North. "
                    "Your dashboard work at South using Sketch and"
                ),
            ),
            dict(id="m", source="memory", text="Prefers hands-on design."),
        ]
        pitch = dict(
            publish=True,
            kind="connection",
            topic="design-fit",
            action="Compare the South role",
            text="Compare the South role with your preference for hands-on design.",
            evidence=["g", "m"],
        )
        with patch.object(
            initiative_model, "_judge", return_value={"candidates": [pitch]}
        ) as judge, patch.object(engine, "deliver", return_value="42") as send:
            engine.tick(
                self.home,
                self.cfg,
                self.now,
                lambda *_: rows,
                initiative_model.suggest,
                send,
            )
            send.assert_not_called()
            self.assertNotIn("South", json.dumps(judge.call_args.args[1]))
        self.assertIn("quiet", engine.command(self.home, "status"))

    def test_own_updates_are_not_evidence_for_a_new_task(self):
        with sqlite3.connect(self.home / "state.db") as db:
            db.executemany(
                "insert into messages(session_id,role,content,timestamp) values('a','assistant',?,?)",
                [(text, self.now) for text in ("I built the importer.", "It is live.")],
            )
        db.close()
        context = initiative_sources.collect(self.home, self.cfg, self.now)
        result = dict(
            topic="import-test",
            kind="approach",
            method="importer",
            action="Test the importer",
            text="Test the importer before relying on it.",
            evidence=[r["id"] for r in context if r["text"].startswith("assistant:")],
        )
        self.assertEqual(len(result["evidence"]), 2)
        with patch.object(
            initiative_model,
            "_judge",
            return_value={"candidates": [dict(result, publish=True)]},
        ), patch.object(engine, "deliver", return_value="12345") as send:
            engine.tick(
                self.home,
                self.cfg,
                self.now,
                initiative_sources.collect,
                initiative_model.suggest,
                send,
            )
            send.assert_not_called()
        self.assertIn("quiet", engine.command(self.home, "status"))

    def test_record_candidate_reasons_without_private_text(self):
        options = [
            dict(publish=False, reason="known", draft="Reuse a previous tool"),
            dict(publish=False, reason="private data"),
            dict(
                publish=True,
                kind="approach",
                method="missing",
                topic="sample",
                action="Try OCR",
                text="Try OCR",
                evidence=["a"],
            ),
        ]
        with patch.object(
            initiative_model, "_judge", return_value={"candidates": options}
        ) as judge:
            engine.tick(
                self.home,
                self.cfg,
                self.now,
                lambda *_: [dict(id="a", source="notes", text="Type forms")],
                initiative_model.suggest,
                self.fail,
            )
            judge.assert_called_once()
        with engine.ledger(self.home) as db:
            self.assertEqual(
                [
                    r[0]
                    for r in db.execute(
                        "select reason from decisions order by position"
                    )
                ],
                ["known", "missing_draft", "method_not_in_text"],
            )

    def test_empty_generation_is_not_a_normal_abstention(self):
        with patch.object(
            initiative_model, "_judge", return_value={"candidates": []}
        ) as judge:
            engine.tick(
                self.home,
                self.cfg,
                self.now,
                initiative_sources.collect,
                initiative_model.suggest,
                self.fail,
            )
            judge.assert_called_once()
        self.assertIn("no candidates", engine.command(self.home, "status"))

    def test_failed_model_does_not_consume_the_digest(self):
        with patch.object(
            initiative_model, "_judge", side_effect=subprocess.TimeoutExpired([], 75)
        ), self.assertRaises(RuntimeError):
            engine.tick(
                self.home,
                self.cfg,
                self.now + 3600 * 3,
                initiative_sources.collect,
                initiative_model.suggest,
            )
        self.assertIn("review failed", engine.command(self.home, "status"))

    def test_cron_profile_path(self):
        plugin = self.home / "plugins" / "hermes-plugin-proactive-assistant"
        plugin.parent.mkdir()
        plugin.symlink_to(ROOT)
        cfg = engine.folder(self.home) / "config.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps(self.cfg))
        engine.command(self.home, "pause")
        result = subprocess.run(
            [sys.executable, str(ROOT / "initiative_cron.py")],
            cwd=self.home,
            env=dict(os.environ, HERMES_HOME=str(self.home)),
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertEqual(result.stdout, b"")
