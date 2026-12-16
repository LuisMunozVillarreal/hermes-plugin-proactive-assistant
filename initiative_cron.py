"""Copy into the active Hermes profile's scripts directory."""

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    script = home / "plugins" / "hermes-plugin-proactive-assistant" / "run.py"
    os.execv(sys.executable, [sys.executable, str(script), "tick"])
