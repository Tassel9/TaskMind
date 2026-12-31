"""Keep installed application files separate from per-user state."""

import os
from pathlib import Path

MANAGED_DESKTOP = os.environ.get("TASKMIND_DESKTOP_MANAGED") == "1"
BACKEND_HOME = (
    Path(os.environ["LOCALAPPDATA"]) / "TaskMind" / "Desktop" / "backend"
    if MANAGED_DESKTOP and os.environ.get("LOCALAPPDATA")
    else Path(__file__).resolve().parents[1]
)
