"""Owner controls. Installation alone never starts a background task."""

from pathlib import Path
import subprocess
import sys


def control(raw_args=""):
    from gateway.session_context import get_session_env
    from hermes_constants import get_hermes_home
    import json
    import os

    home = Path(get_hermes_home())
    try:
        cfg = json.loads(
            (
                home
                / "plugin-data"
                / "hermes-plugin-proactive-assistant"
                / "config.json"
            ).read_text()
        )
    except (OSError, ValueError):
        return "Proactive Assistant needs a local config.json. See the setup guide."
    user = get_session_env("HERMES_SESSION_USER_ID", "")
    if (
        not user
        or user != cfg.get("owner_id")
        or get_session_env("HERMES_SESSION_PLATFORM", "") != "discord"
    ):
        return "Owner only."
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("run.py")),
            "control",
            raw_args or "status",
        ],
        env=dict(os.environ, HERMES_HOME=str(home)),
        capture_output=True,
        text=True,
        timeout=20,
    )
    return (
        result.stdout.strip()
        if not result.returncode
        else "Unable to update Proactive Assistant. Check the local configuration."
    )


def register(ctx):
    ctx.register_command(
        "proactive",
        control,
        description="Inspect or pause suggestions and rate ideas.",
        args_hint="status | pause | resume | use N | dismiss N | later N | ignore N | resolve N",
    )
