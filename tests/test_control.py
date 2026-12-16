import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import tempfile
import sys


class Control(TestCase):
    def test_gateway_command(self):
        path = Path(__file__).resolve().parents[1] / "__init__.py"
        spec = importlib.util.spec_from_file_location("initiative_test_plugin", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        commands = {}

        def register(name, handler, **kwargs):
            commands[name] = handler

        mod.register(SimpleNamespace(register_command=register))
        call = commands["proactive"]
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            data = home / "plugin-data/hermes-plugin-proactive-assistant"
            data.mkdir(parents=True)
            (data / "config.json").write_text(json.dumps({"owner_id": "123"}))
            env = {"HERMES_SESSION_PLATFORM": "discord"}
            with patch.dict(
                sys.modules,
                {
                    "gateway.session_context": SimpleNamespace(get_session_env=env.get),
                    "hermes_constants": SimpleNamespace(get_hermes_home=lambda: home),
                },
            ):
                self.assertEqual(call("pause"), "Owner only.")
                env["HERMES_SESSION_USER_ID"] = "456"
                self.assertEqual(call("pause"), "Owner only.")
                env["HERMES_SESSION_USER_ID"] = "123"
                self.assertEqual(call("pause"), "Paused")
                self.assertIn("Paused", call("status"))
                self.assertEqual(call("resume"), "Resumed")
