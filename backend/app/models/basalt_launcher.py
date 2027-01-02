"""Optional, host-owned launcher for single-model Basalt installations."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from app.paths import MANAGED_DESKTOP

from .types import DEEPSEEK_1214, LOCAL_DEEPSEEK, LOCAL_QWEN

# No paths, arguments or profile names are accepted from the renderer.
PROFILES = {
    LOCAL_DEEPSEEK: ("deepseek", DEEPSEEK_1214),
    LOCAL_QWEN: ("qwen4", "qwen4:35b-a3b-q3"),
}


@dataclass(frozen=True)
class BasaltLauncher:
    python: Path
    controller: Path
    providers: tuple[str, ...]

    def switch(self, provider: str) -> bool:
        if provider not in self.providers or provider not in PROFILES:
            return False
        profile, _ = PROFILES[provider]
        try:
            child = subprocess.run(
                [str(self.python), "-I", "-B", "-X", "utf8", str(self.controller),
                 "switch", profile],
                cwd=self.controller.parent, shell=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=1500,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return child.returncode == 0


def launcher() -> BasaltLauncher | None:
    """Opt in per Windows user, outside conversations and project workspaces."""
    local = os.environ.get("LOCALAPPDATA")
    if not MANAGED_DESKTOP or os.name != "nt" or not local:
        return None
    path = Path(local) / "TaskMind" / "Basalt" / "launcher.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        python = Path(data["python"])
        controller = Path(data["controller"])
        for p, name in ((python, "python.exe"), (controller, "basalt_ctl.py")):
            if (
                not p.is_absolute() or len(p.drive) != 2
                or p.name.lower() != name or not p.is_file()
            ):
                return None
        providers = data["providers"]
        if not isinstance(providers, list) or not all(
            p in PROFILES for p in providers
        ):
            return None
        return BasaltLauncher(python, controller, tuple(dict.fromkeys(providers)))
    except (OSError, TypeError, KeyError, ValueError, RecursionError):
        return None
