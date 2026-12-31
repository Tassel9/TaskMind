"""加载本地 MCP Server 配置。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from app.paths import BACKEND_HOME

from .errors import MCPConfigurationError
from .models import MCPServerConfig, MCPSettings

DEFAULT_MCP_CONFIG_PATH = BACKEND_HOME / ".taskmind" / "mcp.json"


async def load_mcp_settings(
    path: str | Path = DEFAULT_MCP_CONFIG_PATH,
) -> MCPSettings:
    """读取 MCP JSON 配置；文件不存在表示尚未配置服务器。"""

    config_path = Path(path).expanduser().resolve()
    if not config_path.exists():
        return MCPSettings()
    try:
        raw = await asyncio.to_thread(config_path.read_text, encoding="utf-8")
        payload = json.loads(raw)
        return MCPSettings.model_validate(payload)
    except ValidationError as exc:
        fields = ", ".join(
            ".".join(str(p) for p in item["loc"]) + " (" + item["type"] + ")"
            for item in exc.errors(include_input=False, include_context=False)
        )
        raise MCPConfigurationError(f"无法加载 MCP 配置，字段无效 {fields}") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise MCPConfigurationError(
            f"无法加载 MCP 配置 {config_path}: {type(exc).__name__}: {exc}"
        ) from exc


class MCPConfigurationStore:
    """MCP JSON 配置存储：统一校验、去重并原子写入。"""

    def __init__(
        self,
        path: str | Path = DEFAULT_MCP_CONFIG_PATH,
        *,
        trust_db: Path | None = None,
    ) -> None:
        self.path = Path(path).expanduser().resolve()
        # Imported mcp.json files must never be able to grant startup trust.
        self._trust_db = trust_db or self.path.with_suffix(".trust.sqlite3")
        self._lock = asyncio.Lock()
        self._restart_required: set[str] = set()

    def host_confirmed(self, name: str, signature: str) -> bool:
        if not self._trust_db.is_file():
            return False
        try:
            with closing(sqlite3.connect(self._trust_db, timeout=1)) as db:
                return (
                    db.execute(
                        "SELECT 1 FROM mcp_host_trust "
                        "WHERE config=? AND name=? AND signature=?",
                        (str(self.path), name, signature),
                    ).fetchone()
                    is not None
                )
        except sqlite3.Error:
            return False

    def _set_trust(self, name: str, signature: str | None) -> None:
        if signature is None and not self._trust_db.is_file():
            return
        try:
            self._write_trust(name, signature)
        except (sqlite3.Error, OSError) as exc:
            raise MCPConfigurationError("无法保存宿主启动授权") from exc

    def _write_trust(self, name: str, signature: str | None) -> None:
        self._trust_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._trust_db)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS mcp_host_trust (config TEXT NOT NULL, "
                "name TEXT NOT NULL, signature TEXT NOT NULL, "
                "PRIMARY KEY(config, name))"
            )
            if signature is None:
                db.execute(
                    "DELETE FROM mcp_host_trust WHERE config=? AND name=?",
                    (str(self.path), name),
                )
            else:
                db.execute(
                    "INSERT OR REPLACE INTO mcp_host_trust VALUES (?,?,?)",
                    (str(self.path), name, signature),
                )

    async def confirm_host(self, name: str, signature: str) -> None:
        async with self._lock:
            current = await self.load()
            if not any(
                s.name == name and s.sandbox.filesystem == "host"
                for s in current.servers
            ):
                raise ValueError("未找到待确认的宿主 MCP 服务")
            await asyncio.to_thread(self._set_trust, name, signature)
            self._restart_required.add(name)

    async def replace(
        self, original: MCPServerConfig, updated: MCPServerConfig
    ) -> MCPServerConfig:
        async with self._lock:
            current = await self.load()
            if original.name != updated.name or original not in current.servers:
                raise ValueError("服务配置已发生变化，请刷新后再试")
            settings = MCPSettings(
                servers=tuple(updated if s == original else s for s in current.servers)
            )
            await asyncio.to_thread(self._set_trust, original.name, None)
            await asyncio.to_thread(self._write, settings)
            self._restart_required.add(updated.name)
            return updated

    async def load(self) -> MCPSettings:
        """读取当前配置。"""

        return await load_mcp_settings(self.path)

    async def add(self, server: MCPServerConfig) -> MCPSettings:
        """添加一个 Server；名称重复时拒绝且不修改原文件。"""

        return await self.add_many((server,))

    async def check_add_many(
        self,
        servers: tuple[MCPServerConfig, ...],
    ) -> MCPSettings:
        """校验合并后的配置，不写文件、授权或重启状态。"""

        current = await self.load()
        incoming_names = [server.name for server in servers]
        if len(incoming_names) != len(set(incoming_names)):
            raise ValueError("duplicate MCP Server names in import")
        existing_names = {item.name for item in current.servers}
        for name in incoming_names:
            if name in existing_names:
                raise ValueError(f"MCP Server '{name}' already exists")
        return MCPSettings(servers=(*current.servers, *servers))

    async def add_many(
        self,
        servers: tuple[MCPServerConfig, ...],
        *,
        on_commit: Callable[[], object] | None = None,
    ) -> MCPSettings:
        """原子添加服务，写入成功后在传递取消前同步提交同批变更。"""

        async with self._lock:
            # 下载 Skill 期间配置可能发生变化，提交时在锁内重新读取并校验。
            updated = await self.check_add_many(servers)
            incoming_names = [server.name for server in servers]
            for name in incoming_names:
                await asyncio.to_thread(self._set_trust, name, None)
            cancelled = await self._write_additions(updated)
            self._restart_required.update(incoming_names)
            if on_commit is not None:
                on_commit()
            if cancelled is not None:
                raise cancelled
            return updated

    async def _write_additions(
        self, updated: MCPSettings
    ) -> asyncio.CancelledError | None:
        """写线程提交后，持锁等待真实结果，包括等待期间多次收到取消的情况。"""

        writer = asyncio.get_running_loop().run_in_executor(None, self._write, updated)
        cancelled = None
        while not writer.done():
            try:
                # 取消 wait 只中断等待，保留 writer 以便取回写入结果。
                await asyncio.wait((writer,))
            except asyncio.CancelledError as exc:
                cancelled = exc
        try:
            writer.result()
        except Exception as exc:
            if cancelled is not None:
                raise cancelled from exc
            raise
        return cancelled

    async def set_enabled(self, name: str, *, enabled: bool) -> MCPServerConfig:
        """修改 Server enabled；写入后等待 Host 重启生效。"""

        async with self._lock:
            current = await self.load()
            found = next((item for item in current.servers if item.name == name), None)
            if found is None:
                raise KeyError(f"MCP Server '{name}' not found")
            updated_server = found.model_copy(update={"enabled": enabled})
            if not enabled:
                await asyncio.to_thread(self._set_trust, name, None)
            updated = MCPSettings(
                servers=tuple(
                    updated_server if item.name == name else item
                    for item in current.servers
                )
            )
            await asyncio.to_thread(self._write, updated)
            self._restart_required.add(name)
            return updated_server

    async def delete(self, name: str) -> None:
        """从 JSON 删除 Server；当前进程中的连接仍在重启时统一收口。"""

        async with self._lock:
            current = await self.load()
            if not any(item.name == name for item in current.servers):
                raise KeyError(f"MCP Server '{name}' not found")
            await asyncio.to_thread(self._set_trust, name, None)
            updated = MCPSettings(
                servers=tuple(item for item in current.servers if item.name != name)
            )
            await asyncio.to_thread(self._write, updated)
            self._restart_required.add(name)

    def restart_required(self, name: str) -> bool:
        """本进程启动后该 Server 的持久配置是否发生过变化。"""

        return name in self._restart_required

    @property
    def has_pending_changes(self) -> bool:
        """当前 Host 启动后是否写入过任何尚未应用的 MCP 变更。"""

        return bool(self._restart_required)

    def _write(self, settings: MCPSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(
                # Do not materialize defaults on unrelated legacy entries.
                settings.model_dump(mode="json", exclude_unset=True),
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        temporary = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary.exists():
                temporary.unlink()


__all__ = [
    "DEFAULT_MCP_CONFIG_PATH",
    "MCPConfigurationStore",
    "load_mcp_settings",
]
