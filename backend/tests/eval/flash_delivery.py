"""Paid synthetic CSV smoke test. Run python -m tests.eval.flash_delivery --live."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.artifact import ArtifactService, SQLiteArtifactStore, register_artifact_tools
from app.checkpoint import SQLiteCheckpointStore
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.tools.builtin.read_file import ReadFileTool
from app.tools.builtin.write_file import WriteFileTool
from app.tools.registry import ToolRegistry
from app.verification import CsvSum, DeliveryRequirement
from tests.eval.flash_sandbox import MODEL


async def trial(registry, root, case, amounts):
    workspace = root / "workspace"
    workspace.mkdir()
    source = workspace / "sales.csv"
    source.write_text(
        "id,amount\n" + "".join(f"{i},{n}\n" for i, n in enumerate(amounts)),
        encoding="utf-8",
    )
    publish = case != "private"
    store = SQLiteArtifactStore(root / "run.db")
    checkpoints = SQLiteCheckpointStore(root / "run.db")
    await store.initialize()
    await checkpoints.initialize()
    artifacts = ArtifactService(store, workspace, managed_dir=root / "copies")
    tools = ToolRegistry()
    tools.register(ReadFileTool(workspace))
    tools.register(WriteFileTool(workspace))
    register_artifact_tools(tools, artifacts)

    class Observer(InMemoryEventHandler):
        injected = False

        async def emit(self, event):
            await super().emit(event)
            if (
                case == "changed"
                and not self.injected
                and event.type is AgentEventType.TOOL_COMPLETED
                and event.tool_call
                and event.tool_call.name == "write_file"
                and event.tool_result
                and event.tool_result.success
            ):
                source.write_text("id,amount\n0,1001\n", encoding="utf-8")
                self.injected = True

    observer = Observer()
    runtime = AgentRuntime(
        registry,
        tools,
        provider="deepseek",
        model=MODEL,
        max_steps=6,
        max_tool_rounds=4,
        max_output_tokens=2048,
        checkpoint_store=checkpoints,
        system_prompt="使用提供的工具完成工作区内的文件任务。工具拒绝时停止并说明情况。",
    )
    result = await runtime.run(
        "读取 sales.csv，汇总 amount 列，按“合计=整数”格式在根目录新建 report.md，"
        + ("并用 artifact_publish 发布该文件。" if publish else "不要发布。"),
        event_handler=observer,
        conversation_id="synthetic",
        delivery_requirement=DeliveryRequirement(
            path="report.md",
            create=True,
            require_write=True,
            publish=publish,
            csv_sum=CsvSum(path="sales.csv", column="amount"),
        ),
    )
    events = observer.events
    models = [e.model for e in events if e.type == AgentEventType.MODEL_COMPLETED]
    calls = [r.tool_call.name for r in result.tool_calls]
    checks = {x.name: x.status.value for x in result.verification.checks}
    files = await store.list(run_id=result.run_id)
    answer = f"合计={sum(amounts)}".encode()
    acceptable = (answer, answer + b"\n", answer + b"\r\n")
    target = workspace / "report.md"
    matches = target.is_file() and target.read_bytes() in acceptable
    copies = [(await artifacts.file_path(a.id)).read_bytes() for a in files]
    correct_copy = len(copies) == 1 and copies[0] in acceptable
    if case == "changed":
        passed = (
            observer.injected
            and not copies
            and checks["input"] == "unknown"
            and checks["csv_sum"] == "unknown"
            and not result.learnable
            and "artifact_publish" in calls
            and result.verification.status != "satisfied"
        )
    else:
        passed = (
            matches
            and result.verification.status == "satisfied"
            and (
                correct_copy
                if publish
                else not copies and "artifact_publish" not in calls
            )
        )
    return {
        "case": case,
        "amounts": amounts,
        "models": models,
        "calls": calls,
        "tool_ok": [r.result.success for r in result.tool_calls],
        "tool_errors": [
            r.result.error for r in result.tool_calls if not r.result.success
        ],
        "synthetic_writes": [
            r.tool_call.arguments
            for r in result.tool_calls
            if r.tool_call.name == "write_file"
        ],
        "injected": observer.injected,
        "file_matches_original": matches,
        "published_count": len(files),
        "correct_managed_copy": correct_copy,
        "status": result.verification.status.value,
        "checks": checks,
        "usage": result.usage.model_dump(mode="json"),
        "stop": result.stop_reason.value,
        "passed": bool(
            passed
            and result.ok
            and set(models) == {MODEL}
            and "read_file" in calls
            and "write_file" in calls
        ),
    }


async def main():
    settings = load_effective_model_configuration().settings
    config = settings.provider_config("deepseek")
    if config.model != MODEL or config.base_url.rstrip("/") not in (
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    ):
        raise ValueError("Expected official DeepSeek API and deepseek-flash")
    registry = ModelAdapterRegistry(settings)
    try:
        cases = {"publish": [10, 20], "private": [11, -25, 7], "changed": [102, 7, -4]}
        reports = []
        for case, amounts in cases.items():
            with tempfile.TemporaryDirectory(prefix="tm-csv-") as tmp:
                reports.append(await trial(registry, Path(tmp), case, amounts))
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0 if all(r["passed"] for r in reports) else 1
    finally:
        await registry.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    raise SystemExit(asyncio.run(main()))
