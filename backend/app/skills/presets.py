"""首次启动桌面 Host 时将随包技能安装到用户目录。"""

from __future__ import annotations

import logging
from contextlib import ExitStack
from pathlib import Path

from .discovery import MAX_SKILL_FILE_BYTES, safe_skill_dir, safe_skill_file
from .models import SKILL_FILE_NAME, SkillScope
from .parser import parse_skill_document
from .store import SkillStore

logger = logging.getLogger(__name__)
PRESET_ROOT = Path(__file__).with_name("presets")


async def _install_once(store: SkillStore, name: str) -> bool:
    # 标记与技能分开，用户停用或删除后仍然有效。独占创建避免两个 Host 重复安装。
    marker = store.user_dir / f".preset-{name}"
    if marker.exists():
        return False
    directory = safe_skill_dir(PRESET_ROOT, name)
    source = safe_skill_file(directory) if directory else None
    if source is None or source.stat().st_size > MAX_SKILL_FILE_BYTES:
        return False
    document = source.read_bytes()
    parse_skill_document(document.decode("utf-8"), expected_name=name)
    store.user_dir.mkdir(parents=True, exist_ok=True)
    try:
        marker.touch(exist_ok=False)
    except FileExistsError:
        return False
    with ExitStack() as pending:
        pending.callback(marker.unlink, missing_ok=True)
        try:
            for scope in (SkillScope.PROJECT, SkillScope.USER):
                store.check_package_target(name, scope)
        except ValueError:
            # 同名的现有、停用或损坏目录都保留，删除后也不自动补装。
            pending.pop_all()
            return False
        await store.install_package(
            files={SKILL_FILE_NAME: document}, scope=SkillScope.USER, rollback=pending
        )
        pending.pop_all()
    return True


async def install_presets(store: SkillStore) -> tuple[str, ...]:
    """返回本次新增的技能名。某项失败不阻断其他技能或 Host 启动。"""

    try:
        if not PRESET_ROOT.is_dir() or PRESET_ROOT.is_symlink():
            return ()
        names = sorted(entry.name for entry in PRESET_ROOT.iterdir() if entry.is_dir())
    except OSError as exc:
        logger.warning("无法读取预置技能目录 (%s)", type(exc).__name__)
        return ()

    installed = []
    for name in names:
        try:
            if await _install_once(store, name):
                installed.append(name)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.warning("预置技能 %s 安装失败 (%s)", name, type(exc).__name__)
    return tuple(installed)
