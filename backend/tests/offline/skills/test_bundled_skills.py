"""用随包正文验证本地 Host 启动、桌面菜单和模型请求。"""

from app.skills import ACTIVE_SKILL_MESSAGE_NAME
from tests.offline.server.test_agent_server import make_app  # noqa: F401
from tests.offline.server.test_conversation_inbox import _Chat

PRESETS = {
    "data-analysis",
    "frontend-design",
    "mcp-builder",
    "meeting-notes",
    "skill-creator",
    "systematic-debugging",
    "unit-tests",
    "weekly-report",
    "writing-plans",
}


async def test_menu_activates_bundled_skills(
    tmp_path, monkeypatch, make_app,  # noqa: F811
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("TASKMIND_SUBAGENTS", "0")
    app, host, model = make_app(install_skill_presets=True)
    async with app.router.lifespan_context(app):
        chat = _Chat(app, host)
        commands = await chat.call("extension.commands")
        assert {s["name"] for s in commands["skills"]} == PRESETS
        assert all(s["scope"] == "user" for s in commands["skills"])
        assert not commands["tools"]

        provider = host.skill_context_provider
        catalog = provider.render_catalog(await host.skill_store.catalog())
        assert all(f"[{name}]" in catalog for name in PRESETS)
        # 先激活正文最长的组合，验证默认预算足以同时加载。
        skills = [await host.skill_store.load(name) for name in sorted(PRESETS)]
        skills.sort(key=lambda s: provider.active_tokens([s]), reverse=True)
        for start in range(0, len(skills), provider.max_active):
            group = skills[start : start + provider.max_active]
            cid = (await chat.call("conversation.create"))["conversation"].id
            tags = " ".join(f"/skill {s.metadata.name}" for s in group)
            await chat.call(
                "conversation.send", conversation_id=cid, content=f"{tags} 请按要求处理"
            )
            active = [
                m.content for m in model.requests[-1].messages
                if m.name == ACTIVE_SKILL_MESSAGE_NAME
            ]
            assert active == [s.render_instructions() for s in group]
