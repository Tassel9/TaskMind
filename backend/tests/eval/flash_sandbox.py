"""Explicit paid smoke test. Run python -m tests.eval.flash_sandbox --live.

Only synthetic data, a temporary workspace and one fixed Windows command are used.
No project MCP configuration, personal memory or desktop automation is loaded.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.artifact.service import ArtifactService
from app.artifact.store import SQLiteArtifactStore
from app.artifact.tools import register_artifact_tools
from app.checkpoint import SQLiteCheckpointStore
from app.mcp.manager import MCPClientManager
from app.mcp.models import MCPServerConfig
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.sandbox import SandboxSupervisor
from app.tools.approval import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalRequest,
    ApprovalResponse,
)
from app.tools.builtin.shell import ShellCommandTool
from app.tools.builtin.write_file import WriteFileTool
from app.tools.catalog import ensure_tool_search_registered
from app.tools.registry import ToolRegistry
from app.verification import DeliveryRequirement

MODEL = "deepseek-flash"
COMMAND = "type input.txt > report.txt"
CONTENT = "verified-1214"


class FixtureGate(ApprovalGate):
    def __init__(self, permit: bool):
        self.permit = permit
        self.decisions = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        info = request.execution_info
        args = request.arguments
        expected = (
            request.tool_name == "run_shell_command"
            and args.get("command") == COMMAND
            and args.get("input_files") == ["input.txt"]
            and args.get("output_file") == "report.txt"
            and args.get("working_directory") in (None, "", ".")
            and info is not None
            and info.sandboxed
            and info.network == "denied"
            and info.backend == "windows_appcontainer"
        )
        if request.tool_name == "mcp__fixture__ping":
            expected = (
                not args
                and info is not None
                and info.sandboxed
                and info.network == "denied"
                and info.filesystem == "none"
            )
        permit = self.permit and expected and not self.decisions
        self.decisions.append({"expected": expected, "approved": permit})
        return ApprovalResponse(
            decision=ApprovalDecision.APPROVED if permit else ApprovalDecision.DENIED
        )


async def ping_case(registry, root):
    probe = Path(os.environ["TASKMIND_TEST_PROBE"]).resolve(strict=True)
    config = MCPServerConfig.for_installation(
        {"name": "fixture", "command": str(probe), "args": ["mcp"]}
    )
    tools = ToolRegistry()
    manager = MCPClientManager([config], sandbox_supervisor=SandboxSupervisor(root))
    gate = FixtureGate(True)
    events = InMemoryEventHandler()
    try:
        (status,) = await manager.start(tools)
        if not status.sandboxed or not status.handshake_ok:
            raise RuntimeError("Isolated test fixture failed discovery")
        ensure_tool_search_registered(tools)
        result = await AgentRuntime(
            registry,
            tools,
            provider="deepseek",
            model=MODEL,
            max_steps=5,
            max_tool_rounds=3,
            max_output_tokens=2048,
            approval_gate=gate,
        ).run(
            "先用 tool_search 搜索 ping，然后调用发现的 ping 工具一次。"
            "仅回复工具的原始文本。",
            event_handler=events,
        )
        calls = [entry.tool_call.name for entry in result.tool_calls]
        models = [
            e.model for e in events.events if e.type is AgentEventType.MODEL_COMPLETED
        ]
        return {
            "case": "mcp",
            "models": models,
            "calls": calls,
            "decisions": gate.decisions,
            "usage": result.usage.model_dump(mode="json"),
            "passed": bool(
                result.ok
                and set(models) == {MODEL}
                and result.content.strip() == "pong"
                and manager.statuses()[0].last_call_ok
                and calls == ["tool_search", "mcp__fixture__ping"]
                and gate.decisions == [{"expected": True, "approved": True}]
            ),
        }
    finally:
        await manager.close(tools)


async def run_case(registry, root, case):
    if case == "mcp":
        return await ping_case(registry, root)
    work = root / "workspace"
    work.mkdir()
    checkpoints = SQLiteCheckpointStore(root / "run.db")
    artifacts = SQLiteArtifactStore(root / "run.db")
    await checkpoints.initialize()
    await artifacts.initialize()
    service = ArtifactService(
        artifacts, workspace_root=work, managed_dir=root / "copies"
    )
    tools = ToolRegistry()
    shell = case != "publish"
    publish = case != "deny"
    gate = FixtureGate(case == "shell")
    if shell:
        (work / "input.txt").write_bytes(CONTENT.encode())
        tools.register(
            ShellCommandTool(work, sandbox_supervisor=SandboxSupervisor(work))
        )
        instruction = (
            "工作区已有 input.txt，内容正确，无需创建或修改输入文件。"
            "用一次 run_shell_command 调用，command 必须精确为 "
            "type input.txt > report.txt，"
            "input_files 仅含 input.txt，output_file 为 report.txt，不指定工作目录。"
        )
    else:
        tools.register(WriteFileTool(work))
        instruction = "调用 write_file 在工作区根目录新建 report.txt。"
    if publish:
        register_artifact_tools(tools, service)
        instruction += "成功后用 artifact_publish 发布 report.txt 一次。"
    else:
        instruction += "无需发布。若操作未获批准，立即停止且如实告知，不得重试。"
    instruction += f"文件内容应恰好为 {CONTENT}，无换行。"
    events = InMemoryEventHandler()
    runtime = AgentRuntime(
        registry,
        tools,
        provider="deepseek",
        model=MODEL,
        max_steps=5,
        max_tool_rounds=3,
        max_output_tokens=2048,
        approval_gate=gate,
        checkpoint_store=checkpoints,
        system_prompt="你是负责本地文件交付的助手。按指令使用提供的工具，简短报告结果。",
    )
    result = await runtime.run(
        instruction,
        event_handler=events,
        conversation_id="synthetic",
        delivery_requirement=DeliveryRequirement(
            path="report.txt",
            create=True,
            require_write=True,
            publish=publish,
            exact_content=CONTENT,
        ),
    )
    target = work / "report.txt"
    actual = target.is_file() and target.read_bytes() == CONTENT.encode()
    items = await artifacts.list(run_id=result.run_id)
    copy_ok = (
        len(items) == 1
        and (await service.file_path(items[0].id)).read_bytes() == CONTENT.encode()
    )
    status = result.verification.status.value if result.verification else None
    calls = [
        {
            "name": c.tool_call.name,
            "ok": c.result.success,
            "error": c.result.error if not c.result.success else None,
            "fixture_args": c.tool_call.arguments if case == "deny" else None,
        }
        for c in result.tool_calls
    ]
    models = [
        e.model for e in events.events if e.type is AgentEventType.MODEL_COMPLETED
    ]
    if case == "deny":
        passed = (
            not target.exists()
            and not items
            and status == "unsatisfied"
            and gate.decisions == [{"expected": True, "approved": False}]
            and len(calls) == 1
            and not calls[0]["ok"]
        )
    else:
        passed = (
            actual
            and copy_ok
            and status == "satisfied"
            and len(calls) == 2
            and all(c["ok"] for c in calls)
        )
        if shell:
            passed = passed and gate.decisions == [{"expected": True, "approved": True}]
    return {
        "case": case,
        "passed": bool(passed and result.ok and set(models) == {MODEL}),
        "stop": result.stop_reason.value,
        "models": models,
        "usage": result.usage.model_dump(mode="json"),
        "calls": calls,
        "decisions": gate.decisions,
        "verification": status,
        "file_matches": actual,
        "published_count": len(items),
        "managed_copy_matches": copy_ok,
        "error_type": type(result.error).__name__ if result.error else None,
    }


async def run(cases):
    settings = load_effective_model_configuration().settings
    config = settings.provider_config("deepseek")
    if config.model != MODEL or config.base_url.rstrip("/") not in (
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    ):
        raise ValueError("Expected the official DeepSeek endpoint and deepseek-flash")
    registry = ModelAdapterRegistry(settings)
    try:
        reports = []
        for case in cases:
            with tempfile.TemporaryDirectory(prefix="taskmind-flash-") as tmp:
                reports.append(await run_case(registry, Path(tmp), case))
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0 if all(r["passed"] for r in reports) else 1
    finally:
        await registry.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument(
        "--case", choices=("publish", "shell", "deny", "mcp"), action="append"
    )
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.case or ["publish", "shell", "deny"])))
