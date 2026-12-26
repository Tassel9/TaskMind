"""原窗口中的目标与观察编号完全分离。模拟 UIA，不发送系统输入。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.agent.events import InMemoryEventHandler
from app.agent.input_verification import ComputerInputChecks
from app.agent.runtime import AgentRuntime
from app.approval import DesktopApprovalGate, SQLiteApprovalStore
from app.checkpoint import SQLiteCheckpointStore
from app.computer import FakeComputerRuntime, register_computer_tools
from app.computer.win_helper import windows_api
from app.computer.win_helper.handlers import handle_type_text
from app.computer.win_helper.state import SessionState
from app.computer.win_helper.uia_tree import _build_element_info, read_runtime_id
from app.models.types import Message, MessageRole, ToolCall, ToolResult
from app.tools import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalScope,
    AutoApproveGate,
    ConsoleApprovalGate,
    InMemoryPermissionRuleStore,
    ToolExecutor,
    ToolRegistry,
    build_safe_rule,
)
from app.tools.hooks import ToolExecutionContext
from app.verification import DeliveryRequirement
from tests.offline.computer.test_computer_helper_runtime import (
    StubHelperClient,
    _runtime,
)
from tests.offline.computer.test_computer_tools import _fake_registry, _model_response


class Field:
    ControlTypeName = "EditControl"
    Name = "Amount"
    IsPassword = False
    IsReadOnly = False
    ProcessId = 42
    hwnd = 11
    writes = 0

    def __init__(self, identity, value):
        self.identity = identity
        self.Value = value
        self.write_to = self

    def GetRuntimeId(self):
        return self.identity

    def GetTopLevelControl(self):
        return SimpleNamespace(NativeWindowHandle=self.hwnd)

    def GetValuePattern(self):
        return self

    def SetValue(self, text):
        self.writes += 1
        self.write_to.Value = text
        return True


def bind(monkeypatch, control):
    monkeypatch.setattr(windows_api, "process_alive", lambda pid: pid == 42)
    monkeypatch.setattr(windows_api, "is_window", lambda hwnd: hwnd == 11)
    monkeypatch.setattr(windows_api, "get_window_pid", lambda hwnd: 42)
    monkeypatch.setattr(
        windows_api, "send_unicode_text", lambda _: pytest.fail("unexpected input")
    )
    state = SessionState()
    state.begin_session("test-session")
    state.set_target(42, None, None)
    info = _build_element_info(
        control,
        "e2",
        runtime_id=read_runtime_id(control),
        force_focused=True,
        allow_reported_focus=True,
    )
    assert info
    state.attach_observation(
        observation_id="obs-current",
        elements={"e2": info},
        windows={"w1": 11},
        screenshot_mapping=None,
        target_pid=42,
        focused_window=11,
        focused_window_bounds=None,
        focused_element_ref="e2",
    )
    return state


def apply_input(state, *, text="465", mode="replace"):
    receipt = handle_type_text(
        state,
        {
            "session_id": "test-session",
            "expected_observation_id": "obs-current",
            "element_ref": "e2",
            "text": text,
            "mode": mode,
        },
    )
    assert state.cache.is_empty()
    return receipt


@pytest.mark.parametrize("swap", [False, True])
async def test_same_observable_values_opposite_target_outcome(monkeypatch, swap):
    order = Field((1, 4), "111")
    other = Field((1, 5), "111")
    state = bind(monkeypatch, order)
    if swap:
        order.write_to = other
    receipt = apply_input(state)
    visible_order = [other, order] if swap else [order, other]
    assert [c.Value for c in visible_order] == ["465", "111"]
    assert receipt["verification_status"] == ("mismatch" if swap else "verified")
    assert "465" not in json.dumps(receipt) and "111" not in json.dumps(receipt)
    result, _, _, _ = await run_input(receipt)
    assert result.verification.status == ("unsatisfied" if swap else "satisfied")
    assert result.learnable is (not swap)
    assert ("输入要求不符" in result.content) is swap


@pytest.mark.parametrize(
    "mode,old,text,expected,n",
    [
        ("replace", "A", "A", "A", 0),
        ("replace", "A", "", "", 1),
        ("append", "A", "B", "AB", 1),
        ("append", "A", "", "A", 0),
        ("append", "", "B", "B", 1),
    ],
)
def test_approved_semantics_and_noop(monkeypatch, mode, old, text, expected, n):
    order = Field((1, 4), old)
    result = apply_input(bind(monkeypatch, order), mode=mode, text=text)
    assert order.Value == expected and order.writes == n
    assert result["verification_status"] == "verified"
    assert result["delivery_status"] == ("delivered" if n else "not_applicable")


@pytest.mark.parametrize(
    "change",
    [
        {"identity": ()},
        {"identity": (9, 4)},
        {"hwnd": 12},
        {"ProcessId": 100},
        {"IsPassword": True},
        {"IsReadOnly": True},
        {"Value": None},
        {"Value": "222"},
    ],
)
def test_approval_snapshot_drift_refuses_mutation(monkeypatch, change):
    order = Field((1, 4), "111")
    state = bind(monkeypatch, order)
    vars(order).update(change)
    assert apply_input(state)["verification_status"] == "unverified"
    assert order.writes == 0


@pytest.mark.parametrize(
    "change",
    [{"identity": (9, 4)}, {"hwnd": 12}, {"Value": None}, {"IsPassword": True}],
)
def test_identity_lost_after_single_write_never_retries(monkeypatch, change):
    order = Field((1, 4), "111")

    def write(text):
        order.writes += 1
        order.Value = text
        vars(order).update(change)
        return True

    order.SetValue = write
    result = apply_input(bind(monkeypatch, order))
    assert result["verification_status"] == "unverified"
    assert result["delivery_status"] == "delivered"
    assert order.writes == 1


def test_password_not_in_observation(monkeypatch):
    order = Field((1, 4), "must-not-appear")
    order.Name = "must-not-appear"
    order.IsPassword = True
    state = bind(monkeypatch, order)
    assert "must-not-appear" not in json.dumps(state.cache.elements["e2"].to_json())
    assert apply_input(state)["verification_status"] == "unverified"
    assert order.writes == 0


def type_call(call_id):
    return ToolCall(
        id=call_id,
        name="computer_type",
        arguments={"text": "465", "mode": "replace", "element_ref": "e2"},
    )


async def run_input(receipt, *, repeat=False, store=None, recovery=None, delivery=None):
    stub = StubHelperClient(
        result=receipt,
        per_method={
            "observe": {
                "elements": [{"ref": "e2", "role": "text_field", "editable": True}]
            }
        },
    )
    tools = ToolRegistry()
    register_computer_tools(tools, _runtime(stub))
    calls = (type_call("first"),)
    if repeat:
        calls += (type_call("retry"),)
    responses = []
    if not recovery:
        responses.append(
            _model_response(
                tool_calls=(
                    ToolCall(
                        id="snapshot",
                        name="computer_observe",
                        arguments={"include_screenshot": False},
                    ),
                )
            )
        )
    responses.extend(
        (
            _model_response(content="early false claim", tool_calls=calls),
            _model_response(content="model claims done"),
        )
    )
    registry, adapter = _fake_registry(responses)

    async def stream(request, *, on_text_delta, **kwargs):
        response = await adapter.complete(request)
        if response.message.content:
            await on_text_delta(response.message.content)
        return response

    adapter.complete_stream = stream
    handler = InMemoryEventHandler()
    result = await AgentRuntime(
        registry,
        tools,
        provider="fake",
        approval_gate=AutoApproveGate(),
        checkpoint_store=store,
    ).run(
        "按要求填写",
        event_handler=handler,
        recovery_run_id=recovery,
        delivery_requirement=delivery,
    )
    return result, stub, handler, adapter


async def test_mismatch_blocks_repeat_events_and_history(monkeypatch, tmp_path):
    order = Field((1, 4), "111")
    order.write_to = Field((1, 5), "111")
    receipt = apply_input(bind(monkeypatch, order))
    store = SQLiteCheckpointStore(tmp_path / "runs.sqlite")
    await store.initialize()
    result, stub, handler, adapter = await run_input(receipt, repeat=True, store=store)
    assert [m for m, _ in stub.calls] == ["observe", "type_text"]
    assert stub.calls[1][1]["mode"] == "replace"
    assert "input_check_pending" in result.tool_calls[-1].result.error
    assert result.verification.status == "unsatisfied"
    assert not result.learnable
    assert not any(e.delta for e in handler.events)
    for item in [
        *handler.events,
        result,
        await store.get(result.run_id),
        *adapter.requests,
    ]:
        record = item.model_dump_json()
        assert "early false claim" not in record and "model claims done" not in record
        assert '"text":"465"' not in record


async def test_unknown_status_blocks_newer_success_claim_and_done_step():
    result, _, _, _ = await run_input({"verification_status": "verified"})
    assert result.verification.status == "unknown"
    assert "待核实" in result.content and not result.learnable
    check = ComputerInputChecks(status=result.verification.status)
    for args in [
        {"step_status": "done"},
        {"steps": [{"status": "done"}]},
        {"status": "completed"},
    ]:
        assert check.rejection(ToolCall(id="test", name="task_update", arguments=args))


@pytest.mark.parametrize("receipt_ref", ["e3", "", None])
async def test_conflicting_or_missing_receipt_target_cannot_confirm(receipt_ref):
    receipt = {
        "delivery_status": "delivered",
        "verification_status": "verified",
        "evidence": {"mode": "replace", "same_target": True, "value_matches": True},
    }
    if receipt_ref is not None:
        receipt["element_ref"] = receipt_ref
    result, stub, _, _ = await run_input(receipt, repeat=True)
    assert [name for name, _ in stub.calls].count("type_text") == 1
    assert result.verification.status == "unknown" and not result.learnable
    payload = json.loads(result.tool_calls[1].result.output)
    assert payload["verification_status"] == "unverified"
    assert payload["metadata"]["element_ref"] == receipt_ref
    assert not payload["metadata"]["evidence"]

    # The helper also resolves an implicit focused element before dispatch.
    implicit = await _runtime(StubHelperClient(result=receipt)).type(
        "465", mode="replace"
    )
    assert implicit.verification_status == "unverified"


def test_agent_rejects_an_inconsistent_receipt_from_another_runtime():
    check = ComputerInputChecks(observation_id="obs-current")
    check.record(
        type_call("first"),
        ToolResult(
            tool_call_id="first",
            tool_name="computer_type",
            success=True,
            duration_ms=0,
            output=json.dumps(
                {
                    "observation_id": "obs-current",
                    "delivery_status": "delivered",
                    "verification_status": "verified",
                    "success": True,
                    "metadata": {
                        "element_ref": "e3",
                        "evidence": {
                            "mode": "replace",
                            "same_target": True,
                            "value_matches": True,
                        },
                    },
                }
            ),
        ),
    )
    assert check.status == "unknown" and check.blocked


async def test_desktop_and_file_checks_are_both_retained():
    result, _, _, _ = await run_input(
        {}, delivery=DeliveryRequirement(path="report.md")
    )
    assert {c.name for c in result.verification.checks} >= {
        "computer_type",
        "workspace",
    }
    assert "目标控件" in result.content and not result.learnable


async def test_recovery_cannot_reuse_expired_window_identity(tmp_path):
    store = SQLiteCheckpointStore(tmp_path / "runs.sqlite")
    await store.initialize()
    user_message = Message(role=MessageRole.USER, content="按要求填写")
    await store.start("a", conversation_id=None, user_message=user_message)
    await store.before_tools("a", step=1, tool_calls=(type_call("origin"),))
    await store.claim_operation(
        run_id="a",
        call_id="origin",
        tool_name="computer_type",
        workspace=None,
        relative_path=None,
        target_digest="opaque",
        target_version=None,
        supported=False,
    )
    await store.interrupt("a", error="crash")
    await store.start(
        "b", recovery_run_id="a", conversation_id=None, user_message=user_message
    )
    await store.interrupt("b", error="crash")
    result, stub, _, _ = await run_input({}, store=store, recovery="b")
    assert not stub.calls
    assert result.verification.status == "unknown" and not result.learnable
    assert "控件身份已失效" in result.verification.checks[0].detail


async def test_pending_input_preview_reconnects_without_persisting_text(tmp_path):
    path = tmp_path / "approvals.db"
    store = SQLiteApprovalStore(path)
    await store.initialize()
    ready = asyncio.Event()

    async def broadcast(method, params):
        if method == "approval.required":
            assert params["approval"].arguments["text"] == "private-field-marker"
            ready.set()

    gate = DesktopApprovalGate(store, broadcaster=broadcast)
    request = ApprovalRequest(
        tool_name="computer_type",
        tool_call_id="id",
        conversation_id="chat",
        arguments={"text": "private-field-marker", "mode": "append"},
    )
    approval = asyncio.create_task(gate.request_approval(request))
    await asyncio.wait_for(ready.wait(), timeout=4)
    (record,) = await store.list()
    assert record.arguments == {}
    assert gate.with_preview(record).arguments == request.arguments
    with pytest.raises(ValueError, match="cannot remember"):
        await gate.approve(record.id, scope=ApprovalScope.CONVERSATION)
    await gate.approve(record.id)
    assert (await approval).decision == ApprovalDecision.APPROVED
    assert gate.with_preview(record).arguments == {}
    assert b"private-field-marker" not in path.read_bytes()


async def test_old_argument_grants_do_not_follow_an_observation_ref():
    rules = InMemoryPermissionRuleStore()
    call = type_call("id")
    old_grant = build_safe_rule(
        tool_name=call.name,
        arguments=call.arguments,
        scope=ApprovalScope.CONVERSATION,
        scope_id="chat",
    )
    await rules.add(old_grant)

    class Gate(AutoApproveGate):
        calls = 0

        async def request_approval(self, request):
            self.calls += 1
            return ApprovalResponse(decision="approved", scope="conversation")

    gate = Gate()
    tools = ToolRegistry()
    register_computer_tools(tools, FakeComputerRuntime())
    executor = ToolExecutor(tools, rule_store=rules, approval_gate=gate)
    context = ToolExecutionContext(tool_call=call, conversation_id="chat")
    await executor.execute(call, context=context)
    assert gate.calls == 1
    assert await rules.list() == (old_grant,)


async def test_console_cannot_remember_input(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "3")
    result = await ConsoleApprovalGate().request_approval(
        ApprovalRequest(tool_name="computer_type", tool_call_id="id", arguments={})
    )
    assert result.decision == ApprovalDecision.DENIED


async def test_ordinary_chat_still_streams_with_desktop_tools_registered():
    tools = ToolRegistry()
    register_computer_tools(tools, FakeComputerRuntime())
    registry, adapter = _fake_registry([_model_response(content="你好")])
    handler = InMemoryEventHandler()
    observed = []

    async def stream(request, *, on_text_delta, **kwargs):
        await on_text_delta("你")
        observed.extend(e.delta for e in handler.events if e.delta)
        await on_text_delta("好")
        return await adapter.complete(request)

    adapter.complete_stream = stream
    result = await AgentRuntime(registry, tools, provider="fake").run(
        "你好", event_handler=handler
    )
    assert observed == ["你"]
    assert [e.delta for e in handler.events if e.delta] == ["你", "好"]
    assert result.verification is None
