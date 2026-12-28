import unittest, tempfile, json
from pathlib import Path
from unittest.mock import Mock, patch
import engine, initiative_model as model


class Trial(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = dict(
            enabled=True,
            timezone="UTC",
            target="discord:99",
            trial_until=604800,
            owner_id="test",
            gmail=True,
            project_context=True,
            research_queries=["example"],
        )
        self.row = dict(
            id="a", source="travel", text="Booked return next week", expires=500000
        )

    def test_trial(self):
        collect = Mock(side_effect=lambda h, c, t: [dict(self.row, text=str(t))])
        judge = Mock(return_value=None)
        for hour in (8, 10, 13, 16, 19, 21, 8 + 7 * 24):
            engine.tick(self.home, self.cfg, hour * 3600, collect, judge, self.fail)
        self.assertEqual(collect.call_count, 6)
        self.assertEqual(
            [x.args[2] for x in judge.call_args_list], [False, True, False]
        )

    def test_project(self):
        import projects

        projects.update(self.home, self.cfg, 1, [self.row])
        rows = projects.update(
            self.home,
            self.cfg,
            100000,
            [dict(id="b", source="orders", text="Delivery tomorrow", expires=499999)],
        )
        self.assertEqual({r["id"] for r in rows}, {"a", "b"})
        self.assertFalse(projects.update(self.home, self.cfg, 500000, []))
        projects.update(self.home, self.cfg, 1, [self.row])
        self.assertFalse(
            projects.update(self.home, dict(self.cfg, gmail=False), 100001, [])
        )

    def test_offer(self):
        candidate = dict(
            publish=True,
            kind="offer",
            topic="trip",
            text="I can draft a change request before your trip.",
            action="draft a change request",
            evidence=["a"],
        )
        with patch.object(model, "_judge", return_value={"candidates": [candidate]}):
            self.assertEqual(model.suggest([self.row], [], False, {})["topic"], "trip")
            self.assertIsNone(
                model.suggest(
                    [self.row], [dict(topic="trip", feedback="ignore")], False, {}
                )
            )

    def test_project_link(self):
        import projects

        old = dict(
            id="prior",
            source="chat-1",
            text="assistant: Invoice import has already shipped.",
        )
        projects.update(self.home, self.cfg, 1, [old])
        new = [
            dict(id=str(n), source="chat-" + str(n), text="user: Invoice status please")
            for n in range(1, 82)
        ]
        rows = projects.update(self.home, self.cfg, 2, new)
        self.assertIn("prior", [x["id"] for x in rows])

    def test_budget(self):
        rows = [
            dict(id=str(n), source="chat-1", text="user: " + "é" * 750)
            for n in range(80)
        ]
        with patch.object(model, "dispatch", return_value={"candidates": []}) as send:
            model.suggest(rows, [], False, {})
            self.assertLessEqual(len(send.call_args.args[1].encode()), 15000)

    def test_commitments_survive_busy_context(self):
        import projects

        items = [
            dict(source="gmail", id=str(n), text="generic", expires=5000)
            for n in range(50)
        ]
        for n, text in enumerate(
            [
                "Flight details: return 12 January",
                "Delivery cut off: 9 January",
                "Delivery cut off: 11 January",
            ]
        ):
            items.append(
                dict(
                    source="gmail",
                    id="book" + str(n),
                    text="Trip | " + "a" * 700 + " | " + text,
                    expires=4000,
                )
            )
        rows = projects.update(self.home, self.cfg, 10, items)
        with patch.object(model, "dispatch", return_value={"candidates": []}) as send:
            model.suggest(rows, [], False, {})
            self.assertEqual(send.call_args.args[1].count("January"), 3)

    def test_short_evidence_references_resolve_to_original_ids(self):
        row = dict(self.row, id="gmail:abcdef0123456789")
        option = dict(
            publish=True,
            kind="offer",
            topic="trip",
            text="I can draft a change request.",
            action="draft a change request",
            evidence=["e1"],
        )
        with patch.object(model, "dispatch", return_value={"candidates": [option]}):
            self.assertEqual(
                model.suggest([row], [], False, self.cfg)["evidence"], [row["id"]]
            )

    def test_feedback_format(self):
        cfg = dict(self.cfg, trial_until=9999999999)
        send = Mock(return_value="1234")
        ctx = [self.row]
        with patch.object(
            model,
            "_judge",
            return_value={
                "candidates": [
                    dict(
                        publish=True,
                        kind="offer",
                        topic="change",
                        action="draft a request",
                        text="I can draft a request.",
                        evidence=["e1"],
                    )
                ]
            },
        ):
            engine.tick(self.home, cfg, 8 * 3600, lambda *_: ctx, model.suggest, send)
        send.assert_called_once_with(
            "discord:99",
            "I can draft a request.\n\nProactive Assistant #1 · /ideas use 1 | later 1 | dismiss 1 | ignore 1",
        )

    def test_project_notes_are_not_citable_and_require_support(self):
        import projects

        row = dict(id="u", source="chat-work", text="user: I need to automate invoices")
        projects.update(self.home, self.cfg, 10, [row])
        note = dict(
            id="u", goal="Automate invoices", constraint="Manual entry", state="open"
        )
        projects.remember(self.home, 10, [note, dict(note, id="missing")], [row])
        rows = projects.update(self.home, self.cfg, 11, [row])
        self.assertEqual(len(rows), 2)
        self.assertTrue(
            any(
                i["text"].startswith("assistant:") and "Automate invoices" in i["text"]
                for i in rows
            )
        )
        self.assertFalse(projects.update(self.home, self.cfg, 50 * 86400, []))
