"""Local Host workspace selection. A new root always gets its own application."""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from app.conversation.store import DEFAULT_DATABASE_PATH
from app.skill_learning.config import SkillLearningSettings
from app.tools.builtin._workspace import workspace_root_path


class WorkspaceCatalog:
    def __init__(self, database: str | Path | None, *, default: Path | None = None):
        self.base = Path(database or DEFAULT_DATABASE_PATH).expanduser().resolve()
        self.default = workspace_root_path(default)
        self.index = self.base.with_suffix(self.base.suffix + ".workspaces.json")
        self.root = self.default
        self.recent: list[Path] = []
        self.pending = False
        self._restore()

    def _restore(self) -> None:
        try:
            values = json.loads(self.index.read_text("utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(values, list):
            return
        for i, entry in enumerate(values[:10]):
            try:
                root = self.validate(entry)
            except (OSError, ValueError):
                continue
            # A missing project never silently selects the next recent folder.
            if i == 0:
                self.root = root
            if root != self.default and root not in self.recent:
                self.recent.append(root)

    def validate(self, path: object) -> Path:
        if (
            not isinstance(path, str)
            or not path.strip()
            or "\x00" in path
            or path.startswith(("\\\\", "//"))
            or not Path(path).is_absolute()
        ):
            raise ValueError("请选择本机文件夹的完整路径。")
        candidate = Path(path)
        if candidate == self.default:
            return self.default
        try:
            root = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("文件夹已移动或无法访问，请重新选择。") from exc
        if not root.is_dir() or root == root.parent or root.drive.startswith("\\\\"):
            raise ValueError("请选择本机文件夹，不能使用整个磁盘。")
        state = self.base.parent
        if root.is_relative_to(state) or state.is_relative_to(root):
            raise ValueError("请将工作区与 TaskMind 的本地数据目录分开。")
        return root

    def describe(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "default": str(self.default),
            "recent": [str(p) for p in self.recent],
        }

    def remember(self, root: Path) -> None:
        paths = list(dict.fromkeys([root, *self.recent]))[:10]
        self.index.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            dir=self.index.parent, delete=False, mode="w", encoding="utf-8",
        ) as tmp:
            json.dump([str(p) for p in paths], tmp, ensure_ascii=False)
        try:
            os.replace(tmp.name, self.index)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def application_kwargs(self) -> dict[str, Any]:
        """Never load project code, credentials or runtime state from this folder."""
        if self.root == self.default:
            return {"workspace_root": self.default, "database": self.base}
        key = sha256(os.path.normcase(str(self.root)).encode()).hexdigest()[:32]
        home = self.base.parent / (self.base.name + ".workspaces") / key
        return {
            "workspace_root": self.root,
            "database": home / "taskmind.db",
            "tasks_dir": home / "tasks",
            "memory_dir": home / "memory",
            "skills_project_dir": home / "skills",
            "skill_learning_settings": SkillLearningSettings(
                skill_learning_data_dir=home / "skill-learning"
            ),
        }
