"""CLI and script-only scheduler entry point."""

import os
import sys
import time
from pathlib import Path
from engine import command, settings, tick


def main():
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    if sys.argv[1:2] == ["control"]:
        print(command(home, " ".join(sys.argv[2:])))
        return
    if sys.argv[1:] != ["tick"]:
        raise SystemExit(
            "Usage: python run.py tick | control [status|pause|resume|use N|dismiss N|later N|ignore N|resolve N]"
        )
    cfg = settings(home)
    if cfg.get("enabled") is not True:
        return
    from initiative_model import suggest

    if cfg.get("project_context"):
        from projects import collect
    else:
        from initiative_sources import collect

    tick(home, cfg, time.time(), collect, suggest)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(
            f"Proactive Assistant failed ({type(exc).__name__}). Check local configuration and /ideas status."
        ) from None
