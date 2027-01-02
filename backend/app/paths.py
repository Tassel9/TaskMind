"""Keep installed application files separate from per-user state."""

import os
from pathlib import Path

_DESKTOP_MODE = os.environ.get("TASKMIND_DESKTOP_MANAGED")
SOURCE_DESKTOP = _DESKTOP_MODE == "source"
INSTALLED_DESKTOP = _DESKTOP_MODE == "1"
MANAGED_DESKTOP = SOURCE_DESKTOP or INSTALLED_DESKTOP
# Manual server and CLI share the source desktop's settings and credentials.
CREDENTIAL_NAMESPACE = (
    "com.taskmind.desktop" if INSTALLED_DESKTOP else "com.taskmind.source"
)
BACKEND_HOME = (
    Path(os.environ["LOCALAPPDATA"]) / "TaskMind" / "Desktop" / "backend"
    if INSTALLED_DESKTOP and os.environ.get("LOCALAPPDATA")
    else Path(__file__).resolve().parents[1]
)
