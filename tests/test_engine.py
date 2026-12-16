import tempfile, unittest, json
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch
import engine as e


class Engine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cfg = dict(
            owner_id="1",
            chat_ids=["10", "11"],
            target="discord:99",
            timezone="UTC",
            enabled=True,
            research_feeds=["https://news.example/rss"],
            research_topics=["test"],
        )
        self.calls = []
        self.sent = []

    def tick(self, h, day=3, topic=None, body=None, send=None, same=False):
        ts = datetime(2026, 2, day, h, tzinfo=timezone.utc).timestamp()

        def decide(ctx, hist, research, cfg):
            self.calls.append((research, hist))
            return {
                "topic": topic or f"idea-{h}",
                "text": body or f"Consider option {h}",
                "evidence": ["a"],
            }

        def deliver(target, text):
            self.sent.append(text)
            return "12345"

        return e.tick(
            self.home,
            self.cfg,
            ts,
            lambda *_: [
                {"id": "a", "text": "same" if same else str(ts), "source": "chat"}
            ],
            decide,
            send or deliver,
        )

    def test_limits(self):
        for hour in [0, 8, 8, 10, 13, 16, 19, 21, 23]:
            self.tick(hour)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(sum(r for r, _ in self.calls), 1)

    def test_repeat_and_research(self):
        for hour in [8, 10, 13, 16]:
            self.tick(hour, same=True)
        self.assertEqual([r for r, _ in self.calls], [False, True])

    def test_missing_receipt(self):
        with self.assertRaises(RuntimeError):
            self.tick(8, send=lambda *_: None)
        self.assertIn("unconfirmed", e.command(self.home, "status"))
        self.tick(10)
        self.assertFalse(self.sent)

    def test_feedback(self):
        self.tick(8)
        e.command(self.home, "dismiss 1")
        self.tick(10, topic="idea-8")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.calls[-1][1][0]["feedback"], "dismiss")

    def test_later(self):
        self.tick(8)
        e.command(
            self.home,
            "later 1",
            datetime(2026, 2, 3, 8, tzinfo=timezone.utc).timestamp(),
        )
        self.tick(10)
        self.tick(8, day=4)
        self.assertEqual(self.sent[-1].splitlines()[0], self.sent[0].splitlines()[0])
        self.assertIn("#3", self.sent[-1])
        self.assertEqual(len(self.calls), 2)

    def test_unsafe(self):
        with self.assertRaises(ValueError):
            self.tick(8, body="@everyone")
        self.assertFalse(self.sent)

    def test_pause(self):
        e.command(self.home, "pause")
        self.tick(8)
        self.assertFalse(self.calls)

    def test_transport(self):
        with patch("subprocess.run") as sub:
            sub.return_value.returncode = 0
            sub.return_value.stdout = json.dumps(
                {"success": True, "skipped": True, "message_id": "12"}
            )
            self.assertIsNone(e.deliver("discord:99", "Text"))
            sub.return_value.stdout = json.dumps(
                {"success": True, "message_id": "12345"}
            )
            self.assertEqual(e.deliver("discord:99", "Text"), "12345")
