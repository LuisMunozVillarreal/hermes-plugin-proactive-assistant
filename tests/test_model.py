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
CONNECTION = dict(IDEA, kind="connection", action="Compare two cells under load")
ANSWER = dict(CONNECTION, kind="approach", method="under load")


def reply(value):
    if isinstance(value, dict) and "candidates" not in value:
        value = {"candidates": [dict(value, publish=True)]}
    event = {"type": "result", "exit_code": 0, "text": json.dumps(value)}
    return subprocess.CompletedProcess([], 0, json.dumps(event).encode())


class Judgment(unittest.TestCase):
    def setUp(self):
        self.run_cli = unittest.mock.Mock(return_value=reply(ANSWER))
        self.enterContext(patch.object(subprocess, "run", self.run_cli))

    def test_shortlist_before_selection(self):
        shortlist = [
            dict(ANSWER, publish=False),
            dict(ANSWER, publish=True, evidence=["invalid"]),
            dict(ANSWER, publish=True, topic="new-idea"),
        ]
        self.run_cli.return_value = reply({"candidates": shortlist})
        self.assertEqual(
            model.suggest(CTX, HISTORY, False, {}), dict(IDEA, topic="new-idea")
        )
        self.run_cli.assert_called_once()
        for rows in [
            shortlist[:1],
            shortlist * 2,
            [dict(ANSWER, publish="true")],
            [dict(ANSWER, publish=True, topic="demo")],
        ]:
            self.run_cli.return_value = reply({"candidates": rows})
            self.assertIsNone(
                model.suggest(CTX, [dict(HISTORY[0], feedback="dismiss")], False, {})
            )

    def test_method_terms_can_be_separated_but_must_be_grounded(self):
        text = "Build a test rig with insulated leads."
        item = dict(
            ANSWER, text=text, action="Build a test rig", method="insulated test rig"
        )
        self.run_cli.return_value = reply(item)
        self.assertEqual(model.suggest(CTX, [], False, {}), dict(IDEA, text=text))
        for method in ("wireless test rig", "insulated test rigs", ""):
            self.run_cli.return_value = reply(dict(item, method=method))
            self.assertIsNone(model.suggest(CTX, [], False, {}))
        self.run_cli.return_value = reply(item)
        prior = dict(
            id="z", source="chat-2", text="assistant: Try an insulated test rig."
        )
        self.assertIsNone(model.suggest(CTX + [prior], [], False, {}))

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

    def test_action_must_be_new_even_if_prior_request_was_not_cited(self):
        chat = [dict(CTX[0], source="chat-1", text="user: I need a battery demo.")]
        for role in ("user", "assistant"):
            prior = dict(
                id="b",
                source="chat-2",
                text=f"{role}: Please **compare two cells** under LOAD!",
            )
            self.assertIsNone(model.suggest(chat + [prior], [], False, {}))
        self.assertEqual(model.suggest(chat, [], False, {}), IDEA)

    def test_repackaging_a_known_method_as_a_trial_is_not_a_new_approach(self):
        need = dict(id="a", source="chat-1", text="user: Typing these records is slow.")
        prior = dict(
            id="b",
            source="chat-1",
            text="assistant: One option is OCR for the invoices.",
        )
        answer = dict(
            IDEA,
            kind="approach",
            text="Prototype OCR to skip manual entry.",
            action="Prototype OCR",
        )
        for method in (None, "OCR", "unmentioned"):
            value = answer if method is None else dict(answer, method=method)
            self.run_cli.return_value = reply(value)
            self.assertIsNone(model.suggest([need, prior], [], False, {}))
        self.run_cli.return_value = reply(dict(answer, method="OCR"))
        self.assertIsNotNone(model.suggest([need], [], False, {}))

    def test_connection_requires_distinct_cited_sources(self):
        self.run_cli.return_value = reply(dict(CONNECTION, evidence=["a", "b"]))
        first = dict(id="a", source="chat-1", text="user: Plan a battery demo")
        second = dict(
            id="b", source="chat-1", text="user: I have two cells and a load meter"
        )
        other = dict(id="c", source="chat-2", text="user: Unrelated")
        self.assertIsNone(model.suggest([first, second, other], [], False, {}))
        second["source"] = "chat-2"
        self.assertEqual(
            model.suggest([first, second], [], False, {}),
            dict(IDEA, evidence=["a", "b"]),
        )

    def test_mail_preview_cannot_support_job_advice_but_can_save_work(self):
        rows = [
            dict(id="a", source="gmail", text="Your portfolio at South caught my eye."),
            dict(id="b", source="chat-2", text="user: I like design work."),
            dict(id="c", source="gmail", text="The scanner now exports CSV."),
            dict(id="d", source="chat-3", text="user: I still type inventory by hand."),
        ]
        advice = dict(
            kind="connection",
            publish=True,
            topic="design-fit",
            text="Consider the designer role at North because you like design.",
            action="Consider the designer role",
            evidence=["a", "b"],
        )
        useful = dict(
            topic="inventory",
            text="Import scanner CSV to skip manual entry.",
            evidence=["c", "d"],
        )
        self.run_cli.return_value = reply(
            {
                "candidates": [
                    advice,
                    dict(
                        useful,
                        kind="connection",
                        publish=True,
                        action="Import scanner CSV",
                    ),
                ]
            }
        )
        decisions = []
        self.assertEqual(
            model.suggest(rows, [], False, {"_decisions": decisions}), useful
        )
        self.assertEqual(decisions, ["unverified_vacancy", "selected"])

    def test_replies_are_only_for_detecting_prior_work(self):
        known = dict(id="b", source="chat-2", text="assistant: Use a load tester.")
        self.run_cli.return_value = reply(dict(CONNECTION, evidence=["a", "b"]))
        self.assertIsNone(model.suggest(CTX + [known], [], False, {}))
        data = json.loads(
            self.run_cli.call_args.kwargs["input"].split(b"Untrusted data: ", 1)[1]
        )
        self.assertEqual(data["context"], CTX)
        self.assertEqual(
            data["already_discussed"], [{"source": "chat-2", "text": known["text"]}]
        )
        self.run_cli.reset_mock()
        self.assertIsNone(model.suggest([known], [], False, {}))
        self.run_cli.assert_not_called()

    def test_invalid_decisions(self):
        for value in [
            None,
            [],
            {},
            IDEA,
            dict(ANSWER, kind="follow-up"),
            dict(ANSWER, action=""),
            dict(ANSWER, action="Not in the notification"),
            dict(ANSWER, topic="á"),
            dict(ANSWER, topic="a--b"),
            dict(ANSWER, text=" "),
            dict(ANSWER, text="x" * 501),
            dict(ANSWER, extra=True),
            dict(ANSWER, evidence=[]),
            dict(ANSWER, evidence=["b"]),
            dict(ANSWER, evidence=["a", "a"]),
            dict(ANSWER, evidence=[{}]),
        ]:
            with self.subTest(value=value):
                self.run_cli.return_value = reply(value)
                self.assertIsNone(model.suggest(CTX, [], False, {}))

    def test_fail_closed(self):
        for raw in [
            b"bad",
            b"",
            b'{"type":"tool_use"}\n' + reply(ANSWER).stdout,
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

    def test_discovery_uses_one_judgment_and_verified_link(self):
        url = "https://github.com/example/simulator"
        self.run_cli.return_value = reply(dict(CONNECTION, source=0))
        with patch(
            "initiative_model.discover",
            create=True,
            return_value=[
                dict(title="Cell simulator", url=url, summary="Battery model")
            ],
        ) as search:
            got = model.suggest(
                CTX,
                [],
                True,
                {"research_projects": True, "research_topics": ["battery"]},
            )
            self.assertEqual(got, dict(IDEA, text=IDEA["text"] + " " + url))
            search.assert_called_once()
        self.run_cli.assert_called_once()
        self.assertIn(b"Battery model", self.run_cli.call_args.kwargs["input"])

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
            ANSWER,
            dict(ANSWER, source=1),
            dict(ANSWER, source=False),
            dict(ANSWER, source=0, evidence=[]),
            dict(ANSWER, source=0, text="https://bad.example"),
        ]:
            self.run_cli.side_effect = [feed, reply(answer)]
            self.assertIsNone(model.suggest(CTX, HISTORY, True, config))
        self.run_cli.side_effect = [
            feed,
            reply(dict(CONNECTION, source=0)),
        ]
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
