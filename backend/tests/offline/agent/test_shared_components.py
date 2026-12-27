"""Offline shared-budget checks with real injection, file reads, and evidence."""

from app.agent.context_session import RuntimeContextSession
from app.agent.event_stream import EventEmitter
from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import ContextManager, ContextSettings, TokenEstimator
from app.context.elastic import BudgetMode
from app.evidence import EvidenceRecorder, SQLiteEvidenceStore
from app.memory import (
    CORE_MEMORY_MESSAGE_NAME,
    MEMORY_POLICY_MESSAGE_NAME,
    MemoryManager,
)
from app.models.types import Message, MessageRole, ModelUsage, ToolCall, ToolResult
from app.skills import (
    ACTIVE_SKILL_MESSAGE_NAME,
    SKILL_CATALOG_MESSAGE_NAME,
    SkillContextProvider,
    SkillStore,
)
from app.tools import ToolRegistry
from app.tools.builtin.read_file import ReadFileTool
from tests.offline.agent.test_agent_runtime import fake_registry, model_response


async def _components(root, active_limit):
    memory = MemoryManager(root / "memory", hybrid_search_enabled=False)
    await memory.initialize()
    await memory.core.update("Botanical archive of the town garden.")
    store = SkillStore(root / "user", root / "project")
    await store.initialize()
    directory = store.project_dir / "botany"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\nname: botany\ndescription: Botanical survey.\n"
        "allowed-tools: [read_file]\n---\n\nNote the colour of the roses.\n",
        encoding="utf-8",
    )
    return dict(
        memory_manager=memory,
        skill_store=store,
        skill_context_provider=SkillContextProvider(
            max_tokens=active_limit, max_active=4, catalog_max_tokens=2048
        ),
    )


async def test_injection_keeps_roles_scope_and_trusted_source_slices(tmp_path):
    session = RuntimeContextSession(
        **await _components(tmp_path, 4096), task_context_provider=None
    )
    fake = Message(role=MessageRole.USER, name=CORE_MEMORY_MESSAGE_NAME, content="X")
    args = dict(
        conversation_id="c", recovery_checkpoint=None, trailing_system_messages=(fake,)
    )
    plain = await session.build(**args)
    shared = await session.build(**args, collect_shared=True)
    assert plain.messages == shared.messages and plain.shared_components is None
    assert session.active_skill_tool_scope is None
    assert shared.shared_components.capacity == 8144
    assert [m.name for m in shared.shared_components.messages] == [
        CORE_MEMORY_MESSAGE_NAME,
        SKILL_CATALOG_MESSAGE_NAME,
    ]
    assert shared.shared_components.messages[0].role is MessageRole.USER
    assert fake not in shared.shared_components.messages
    assert any(
        m.name == MEMORY_POLICY_MESSAGE_NAME and m.role is MessageRole.SYSTEM
        for m in shared.messages
    )
    await session.activate_skill(
        ToolResult(
            tool_call_id="read",
            tool_name="skill_read",
            success=True,
            duration_ms=1,
            output='{"found": true, "name": "botany"}',
        ),
        emitter=EventEmitter(
            handler=InMemoryEventHandler(), run_id="r", conversation_id="c"
        ),
        step=1,
    )
    active = await session.build(**args, collect_shared=True)
    assert session.active_skill_tool_scope == frozenset({"read_file"})
    assert active.shared_components.messages[-1].name == ACTIVE_SKILL_MESSAGE_NAME
    assert active.shared_components.messages[-1].role is MessageRole.SYSTEM
    assert active.messages == (await session.build(**args)).messages


async def test_missing_and_failed_sources_are_distinct(tmp_path):
    args = dict(
        conversation_id="c",
        recovery_checkpoint=None,
        trailing_system_messages=(),
        collect_shared=True,
    )
    session = RuntimeContextSession(
        memory_manager=None,
        skill_store=None,
        skill_context_provider=None,
        task_context_provider=None,
    )
    assert (await session.build(**args)).shared_components is None
    options = await _components(tmp_path, 4096)
    options["memory_manager"].core.path.write_text(" tomato" * 4096)
    broken = RuntimeContextSession(**options, task_context_provider=None)
    for _ in range(2):
        assert (await broken.build(**args)).shared_components.capacity == 0


async def _run(root, mode, active_limit):
    options = await _components(root, active_limit)
    files = root / "workspace"
    files.mkdir()
    store = SQLiteEvidenceStore(root / "archive.sqlite")
    await store.initialize()
    tools = ToolRegistry()
    tools.register(ReadFileTool(files))
    responses = []
    for i in range(5):
        path = f"plot-{i}.txt"
        (files / path).write_text(
            "".join(f"entry{j:03d},zone=212,count=3012\n" for j in range(194))
            + f"plot {i}\n",
            newline="",
            encoding="utf-8",
        )
        call = ToolCall(id=f"read_{i}", name="read_file", arguments={"path": path})
        responses.append(
            model_response(
                tool_calls=(call,),
                usage=ModelUsage(
                    model_calls=1,
                    input_tokens=1200 + 2100 * i,
                    output_tokens=24,
                    uncached_input_tokens=1200,
                    cached_input_tokens=2100 * i,
                    total_tokens=1224 + 2100 * i,
                ),
            )
        )
    registry, adapter = fake_registry([*responses, model_response(content="ok")])
    adapter.config = adapter.config.model_copy(
        update={"provider": "deepseek", "model": "deepseek-flash"}
    )
    settings = ContextSettings(_env_file=None, context_budget_mode=mode)
    agent = AgentRuntime(
        registry,
        tools,
        provider="fake",
        system_prompt="Fixture experiment 42",
        tool_output_recorder=EvidenceRecorder(store),
        context_manager=ContextManager(context_settings=settings),
        **options,
    )
    events = InMemoryEventHandler()
    result = await agent.run(
        "Read plot-0.txt through plot-4.txt.", conversation_id="c", event_handler=events
    )
    assert result.ok and len(adapter.requests) == 6
    assert all(r.result.evidence_id for r in result.tool_calls)
    assert all(
        not m.name
        or m.name not in {SKILL_CATALOG_MESSAGE_NAME, CORE_MEMORY_MESSAGE_NAME}
        for m in result.messages
    )
    starts = [e for e in events.events if e.type is AgentEventType.MODEL_STARTED]
    assert len(starts) == 6
    return starts, adapter.requests


async def test_runtime_limits_only_the_tool_loan_on_identical_injections(tmp_path):
    high, a = await _run(tmp_path / "high", BudgetMode.SHARED, 4096)
    low, b = await _run(tmp_path / "low", BudgetMode.SHARED, 32)
    dynamic, c = await _run(tmp_path / "control", BudgetMode.DYNAMIC, 32)
    assert high[0].tool_budget_allocation.reason == "no_signal"
    generous = high[-1].tool_budget_allocation
    tight = low[-1].tool_budget_allocation
    assert generous.shared_capacity == 8144 and tight.shared_capacity == 4080
    assert generous.shared_used == tight.shared_used > 0
    assert tight.shared_available == tight.shared_capacity - tight.shared_used
    assert tight.ceiling == tight.base + tight.shared_available
    assert generous.reason == dynamic[-1].tool_budget_allocation.reason == "granted"
    assert tight.reason == "shared_limit" and tight.effective == tight.base
    # Archived receipts have distinct ids; compare the same decision region.
    for step in (high[-1], low[-1], dynamic[-1]):
        assert tight.ceiling < step.tool_result_tokens_before <= generous.ceiling
    assert high[-1].tool_result_tokens_after > low[-1].tool_result_tokens_after
    assert all(req.tools == a[0].tools for req in [*a, *b, *c])
    fixed = tuple(m for m in a[0].messages if m.name)
    assert fixed and all(
        tuple(m for m in r.messages if m in fixed) == fixed for r in [*a, *b, *c]
    )
    billable = tuple(
        m
        for m in fixed
        if m.name in {CORE_MEMORY_MESSAGE_NAME, SKILL_CATALOG_MESSAGE_NAME}
    )
    assert tight.shared_used == TokenEstimator().estimate_messages(
        billable, provider=low[-1].provider, model=low[-1].model
    )
    assert "Botanical" not in low[-1].model_dump_json()
