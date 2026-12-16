import json
import subprocess
import unittest
from unittest.mock import patch

import initiative_model as model

CTX = [{"id": "a", "source": "notes", "text": "Plan a battery demo"}]
HISTORY = [{"topic": "demo", "feedback": "prefer experiments", "text": "Try a quiz"}]
IDEA = {
    "topic": "battery-test",
    "text": "Compare two cells under load.",
    "evidence": ["a"],
}


def reply(value):
    event = {"type": "result", "exit_code": 0, "text": json.dumps(value)}
    return subprocess.CompletedProcess([], 0, json.dumps(event).encode())


class Judgment(unittest.TestCase):
    def setUp(self):
        self.run_cli = unittest.mock.Mock(return_value=reply(IDEA))
        self.enterContext(patch.object(subprocess, "run", self.run_cli))

    def test_isolated(self):
        self.assertEqual(model.suggest(CTX, HISTORY, False, {}), IDEA)
        args, kw = self.run_cli.call_args
        cmd = args[0]
        for flag, val in [
            ("--model", "gpt-6-luna"),
            ("--provider", "openai-codex"),
            ("--toolsets", "context_engine"),
            ("--max-turns", "1"),
            ("--query-file", "-"),
            ("--format", "stream-json"),
        ]:
            self.assertEqual(cmd[cmd.index(flag) + 1], val)
        self.assertIn("--safe-mode", cmd)
        self.assertNotIn("--run-budget", cmd)
        self.assertNotIn(CTX[0]["text"], str(cmd))
        self.assertIn(b"prefer experiments", kw["input"])
        self.assertLessEqual(kw["timeout"], 90)

    def test_invalid_decisions(self):
        for value in [
            None,
            [],
            {},
            dict(IDEA, topic="á"),
            dict(IDEA, topic="a--b"),
            dict(IDEA, text=" "),
            dict(IDEA, text="x" * 501),
            dict(IDEA, extra=True),
            dict(IDEA, evidence=[]),
            dict(IDEA, evidence=["b"]),
            dict(IDEA, evidence=["a", "a"]),
            dict(IDEA, evidence=[{}]),
        ]:
            with self.subTest(value=value):
                self.run_cli.return_value = reply(value)
                self.assertIsNone(model.suggest(CTX, [], False, {}))

    def test_fail_closed(self):
        for raw in [
            b"bad",
            b"",
            b'{"type":"tool_use"}\n' + reply(IDEA).stdout,
            b'{"type":"result","exit_code":0,"text":"bad"}',
        ]:
            self.run_cli.return_value = subprocess.CompletedProcess([], 0, raw)
            with self.assertRaises(RuntimeError):
                model.suggest(CTX, [], False, {})
        for error in [
            FileNotFoundError(),
            subprocess.TimeoutExpired([], 75),
            subprocess.CalledProcessError(1, []),
        ]:
            self.run_cli.side_effect = error
            with self.assertRaises(RuntimeError):
                model.suggest(CTX, [], False, {})

    def test_bounded_input(self):
        for ctx in [[], [{}], CTX * 2]:
            self.assertIsNone(model.suggest(ctx, [], False, {}))
        self.run_cli.assert_not_called()
        ctx = [dict(CTX[0], text="a" * 100000, ignored="private-canary")]
        model.suggest(ctx, [], False, {"model": "other"})
        self.assertIn("other", self.run_cli.call_args.args[0])
        data = self.run_cli.call_args.kwargs["input"]
        self.assertNotIn(b"private-canary", data)
        self.assertLess(len(data), 5000)

    def test_research_requires_config_and_matching_source(self):
        self.assertIsNone(model.suggest(CTX, HISTORY, True, {}))
        self.run_cli.assert_not_called()
        url = "https://news.example/cells"
        config = {
            "research_feeds": ["https://news.example/rss"],
            "research_topics": ["cells"],
        }
        feed = subprocess.CompletedProcess(
            [], 0, json.dumps([{"title": "Cells", "url": url}]).encode()
        )
        for answer in [
            IDEA,
            dict(IDEA, source=1),
            dict(IDEA, source=False),
            dict(IDEA, source=0, evidence=[]),
            dict(IDEA, source=0, text="https://bad.example"),
        ]:
            self.run_cli.side_effect = [feed, reply(answer)]
            self.assertIsNone(model.suggest(CTX, HISTORY, True, config))
        self.run_cli.side_effect = [feed, reply(dict(IDEA, source=0))]
        got = model.suggest(CTX, HISTORY, True, config)
        self.assertEqual(got, dict(IDEA, text=IDEA["text"] + " " + url))
        fetch, judge = self.run_cli.call_args_list[-2:]
        self.assertNotIn("battery", str(fetch))
        self.assertNotIn("experiments", str(fetch))
        self.assertIn(b"Cells", judge.kwargs["input"])


class Feeds(unittest.TestCase):
    @patch("initiative_model._download")
    def test_feed_filters(self, download):
        url = "https://news.example/rss"
        download.return_value = b"""<rss><channel>
        <item><title>Other</title><link>https://news.example/b</link></item>
        <item><title>Cells</title><link>https://other.example/c</link></item>
        <item><title>Cells</title><link>https://news.example/a</link></item>
        </channel></rss>"""
        self.assertEqual(
            model._collect([url], ["cells"]),
            [{"title": "Cells", "url": "https://news.example/a"}],
        )
        download.assert_called_once_with(url)
        download.return_value = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Cells</title><link href="https://news.example/page"/></entry></feed>'
        self.assertEqual(
            model._collect([url], ["cells"])[0]["url"], "https://news.example/page"
        )
        for body in [b"bad", b"<!DOCTYPE feed>" + download.return_value, b" " * 300000]:
            download.return_value = body
            self.assertEqual(model._collect([url], ["cells"]), [])

    @patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))])
    @patch("socket.create_connection")
    def test_no_private_network(self, connect, dns):
        for url in [
            "http://feed.example",
            "https://feed.example",
            "https://user@feed.example",
            "file:///test",
            "https://127.0.0.1/feed",
        ]:
            self.assertEqual(model._collect([url], ["cells"]), [])
        connect.assert_not_called()
