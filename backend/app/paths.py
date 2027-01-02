"""Keep installed application files separate from per-user state."""

import os
from pathlib import Path

SOURCE_DESKTOP = os.environ.get("TASKMIND_DESKTOP_MANAGED") == "source"
MANAGED_DESKTOP = SOURCE_DESKTOP or os.environ.get("TASKMIND_DESKTOP_MANAGED") == "1"
CREDENTIAL_NAMESPACE = (
    "com.taskmind.source" if SOURCE_DESKTOP else "com.taskmind.desktop"
)
BACKEND_HOME = (
    Path(os.environ["LOCALAPPDATA"]) / "TaskMind" / "Desktop" / "backend"
    if MANAGED_DESKTOP and not SOURCE_DESKTOP and os.environ.get("LOCALAPPDATA")
    else Path(__file__).resolve().parents[1]
)
