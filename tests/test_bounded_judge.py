import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

import engine


class JudgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = dict(default="model-a", provider="provider-a")
        self.route = dict(
            provider="provider-a",
            api_mode="codex_responses",
            api_key="synthetic",
            base_url="https://invalid.test",
        )
        self.resolve = MagicMock(return_value=self.route)
        self.factory = MagicMock()
        self.client = self.factory.return_value.__enter__.return_value
        self.stream = self.client.responses.create.return_value.__enter__.return_value
        self.response = Obj(
            status="completed",
            output_text='{"ok":true}',
            output=[Obj(type="message")],
            usage=Obj(input_tokens=15, output_tokens=5, total_tokens=20),
        )
        self.stream.__iter__.return_value = [
            Obj(type="response.completed", response=self.response)
        ]
        modules = patch.dict(
            sys.modules,
            {
                "hermes_cli.config": Obj(load_config=lambda: {"model": self.config}),
                "hermes_cli.runtime_provider": Obj(
                    resolve_runtime_provider=self.resolve
                ),
                "agent.auxiliary_client": Obj(_create_openai_client=self.factory),
            },
        )
        modules.start()
        self.addCleanup(modules.stop)

    def call(self, prompt="judge", now=1):
        from bounded_judge import judge

        return judge(self.home, prompt, now)

    def test_default_is_resolved_for_each_bounded_request(self):
        for suffix in ("a", "b"):
            self.config.update(default="model-" + suffix, provider="provider-" + suffix)
            self.route["provider"] = self.config["provider"]
            self.assertEqual(self.call(), {"ok": True})
            self.resolve.assert_called_with(
                requested=self.config["provider"], target_model=self.config["default"]
            )
            self.assertEqual(self.factory.call_args.kwargs["max_retries"], 0)
            args = self.client.responses.create.call_args.kwargs
            self.assertEqual(args["model"], self.config["default"])
            self.assertEqual(args["max_output_tokens"], 1024)
            self.assertFalse(args.get("tools"))
            self.assertFalse(args["store"])
        self.assertEqual(self.client.responses.create.call_count, 2)

    def charges(self):
        with engine.ledger(self.home) as db:
            return [
                row[0] for row in db.execute("SELECT tokens FROM judgments ORDER BY id")
            ]

    def test_committed_reservation_and_actual_charge(self):
        before = []

        def send(**kwargs):
            before.append(self.charges())
            return self.client.responses.create.return_value

        self.client.responses.create.side_effect = send
        self.call()
        self.assertEqual(before, [[5 + 512 + 1024]])
        self.assertEqual(self.charges(), [20])

    def test_failed_dispatch_consumes_slot_without_leaking_error(self):
        self.client.responses.create.side_effect = ValueError("synthetic")
        for _ in range(4):
            with self.assertRaises(RuntimeError) as err:
                self.call()
            self.assertNotIn("synthetic", str(err.exception))
        self.assertEqual(self.client.responses.create.call_count, 3)
        self.assertEqual(self.charges(), [1541] * 3)
        self.client.responses.create.side_effect = None
        self.assertEqual(self.call(now=86400), {"ok": True})

    def test_daily_token_budget_and_byte_limit(self):
        with self.assertRaises(RuntimeError):
            self.call("é" * 16385)
        self.client.responses.create.side_effect = TimeoutError()
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.call("é" * 16384)
        self.assertEqual(self.client.responses.create.call_count, 1)

    def test_chat_default_uses_completion_limit(self):
        self.route["api_mode"] = "chat_completions"
        create = self.client.chat.completions.create
        create.return_value = Obj(
            choices=[
                Obj(
                    finish_reason="stop",
                    message=Obj(content='{"ok":true}', tool_calls=None),
                )
            ],
            usage=Obj(prompt_tokens=15, completion_tokens=5, total_tokens=20),
        )
        self.assertEqual(self.call(), {"ok": True})
        self.assertEqual(create.call_args.kwargs["max_completion_tokens"], 1024)
        self.assertFalse(create.call_args.kwargs.get("tools"))
        self.client.responses.create.assert_not_called()

    def test_rejects_non_objects_and_ambiguous_json_but_accounts_usage(self):
        for text in ("[]", '{"a":1,"a":2}', '{"a":NaN}'):
            self.response.output_text = text
            with self.assertRaises(RuntimeError):
                self.call()
        self.assertEqual(self.charges(), [20] * 3)

    def test_bad_usage_or_tool_output_never_returns_a_judgment(self):
        self.response.output = [Obj(type="function_call")]
        with self.assertRaises(RuntimeError):
            self.call()
        self.response.output = [Obj(type="message")]
        self.response.usage.output_tokens = 1025
        self.response.usage.total_tokens = 1040
        with self.assertRaises(RuntimeError):
            self.call()
        self.response.usage = None
        with self.assertRaises(RuntimeError):
            self.call()
        self.assertEqual(self.charges(), [20, 1040, 1541])

    def test_no_fallback_on_route_mismatch(self):
        self.route["provider"] = "other"
        with self.assertRaises(RuntimeError):
            self.call()
        self.factory.assert_not_called()
