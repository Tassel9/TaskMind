"""输入框斜杠菜单按运行时目录列举扩展，不启动新连接。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.mcp import (
    MCPClientManager,
    MCPConfigurationStore,
    MCPRemoteTool,
    MCPServerConfig,
)
from app.server.rpc.dispatcher import RpcContext, RpcDispatcher
from app.server.rpc.methods import extensions
from app.skills import SkillScope, SkillStore
from app.tools import ToolRegistry


@pytest.fixture
def commands(tmp_path):
    app = SimpleNamespace(
        skill_store=SkillStore(tmp_path / "user", tmp_path / "project"),
        tool_registry=ToolRegistry(),
        mcp_config_store=MCPConfigurationStore(tmp_path / "mcp.json"),
        mcp_manager=None,
        mcp_error=None,
    )
    dispatcher = RpcDispatcher()
    extensions.register(dispatcher)
    ctx = RpcContext(app, SimpleNamespace())

    async def read():
        return await dispatcher.dispatch("extension.commands", {}, ctx)

    return app, read


async def test_commands_resolve_skills_as_runtime_does(commands):
    app, read = commands
    for scope in [SkillScope.USER, SkillScope.PROJECT]:
        await app.skill_store.install(
            name="summarize", scope=scope, description=scope.value, instructions="body"
        )
    for scope in [SkillScope.PROJECT, SkillScope.USER]:
        result = await read()
        assert result["skills"] == [
            {"name": "summarize", "scope": scope.value, "description": scope.value}
        ]
        await app.skill_store.set_enabled(name="summarize", scope=scope, enabled=False)
    assert (await read())["skills"] == []


async def test_commands_filter_live_tools_and_preserve_approval(commands, monkeypatch):
    app, read = commands
    clients = {}

    def factory(config):
        clients[config.name] = SimpleNamespace(
            start=AsyncMock(),
            close=AsyncMock(),
            list_tools=AsyncMock(
                return_value=[
                    MCPRemoteTool(name="find.docs", description="搜索文档"),
                ]
            ),
            call_tool=AsyncMock(),
        )
        return clients[config.name]

    settings = await app.mcp_config_store.add_many(
        tuple(
            MCPServerConfig(
                name=name,
                command="unused",
                env={"KEY": "secret"},
                permission=permission,
            )
            for name, permission in (
                ("docs", "human_approval"),
                ("wiki", "allowed"),
                ("private", "forbidden"),
                ("inactive", "allowed"),
                ("missing", "allowed"),
                ("pending", "allowed"),
            )
        )
    )
    app.mcp_manager = MCPClientManager(settings.servers, client_factory=factory)
    await app.mcp_manager.start(app.tool_registry)
    app.tool_registry.unregister("mcp__missing__find_docs")
    path = app.mcp_config_store.path
    await app.mcp_config_store.set_enabled("inactive", enabled=False)
    app.mcp_config_store = MCPConfigurationStore(path)
    await app.mcp_config_store.set_enabled("pending", enabled=False)
    await app.mcp_config_store.set_enabled("pending", enabled=True)
    monkeypatch.setattr(extensions, "preflight_mcp", lambda *_: pytest.fail("预检"))

    assert await read() == {
        "skills": [],
        "tools": [
            {
                "name": f"mcp__{name}__find_docs",
                "server": name,
                "description": "搜索文档",
                "permission": permission,
            }
            for name, permission in (("docs", "human_approval"), ("wiki", "allowed"))
        ],
        "mcp_error": False,
    }
    # 其他进程直接改配置时，本进程的 restart_required 集合不会更新。
    external = MCPConfigurationStore(path)
    docs, wiki = settings.servers[:2]
    await external.replace(docs, docs.model_copy(update={"command": "other"}))
    changed_wiki = wiki.model_copy(update={"permission": docs.permission})
    await external.replace(wiki, changed_wiki)
    assert not app.mcp_config_store.restart_required("docs")
    assert (await read())["tools"] == []
    await external.delete("docs")
    await external.replace(changed_wiki, wiki)
    assert [tool["server"] for tool in (await read())["tools"]] == ["wiki"]

    for client in clients.values():
        client.start.assert_awaited_once()
        client.list_tools.assert_awaited_once()
        client.call_tool.assert_not_awaited()
    await app.mcp_manager.close()
    assert (await read())["tools"] == []


@pytest.mark.parametrize("invalid", [b"{", b"\xff"])
async def test_commands_keep_skills_when_mcp_config_is_broken(commands, invalid):
    app, read = commands
    await app.skill_store.install(name="demo", description="演示", instructions="正文")
    app.mcp_manager = MCPClientManager(())
    app.mcp_config_store.path.write_bytes(invalid)
    assert await read() == {
        "skills": [{"name": "demo", "description": "演示", "scope": "project"}],
        "tools": [],
        "mcp_error": True,
    }
