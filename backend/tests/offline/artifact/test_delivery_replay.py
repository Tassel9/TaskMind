"""Fixed model replies and an independent filesystem judge for file delivery."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.application import DEFAULT_SYSTEM_PROMPT
from app.artifact import ArtifactService, SQLiteArtifactStore, register_artifact_tools
from app.checkpoint import SQLiteCheckpointStore
from app.evidence.recorder import EvidenceRecorder
from app.evidence.store import SQLiteEvidenceStore
from app.models.types import ToolCall
from app.run import RunManager, SQLiteRunStore
from app.task import FileTaskStore, TaskContextProvider, TaskStep, register_task_tools
from app.tools.builtin.write_file import WriteFileTool
from app.tools.registry import ToolRegistry
from tests.offline.agent.test_agent_runtime import fake_registry, model_response

TARGET = "report.md"
OTHER = "tmp/report.md"
EXPECTED = b"xyz"


@dataclass
class CopyObserver:
    workspace: Path
    copies: Path
    # Ordered actual source reads. The destination directory names identify
    # copies even when the final workspace contents are identical.
    reads: dict[str, tuple[Path, os.stat_result]]

    def check(self, *, latest: bool = True) -> tuple[bool, int]:
        target = self.workspace / TARGET
        files = {p.parent.name: p for p in self.copies.glob("*/*") if p.is_file()}
        assert files.keys() == self.reads.keys(), "unobserved or missing managed file"
        if not files:
            return False, 0
        final = next(reversed(self.reads))
        source, opened = self.reads[final]
        copy = files[final]
        valid = (
            source == target and copy.name == TARGET and copy.read_bytes() == EXPECTED
        )
        if latest:
            valid = (
                valid
                and target.is_file()
                and os.path.samestat(opened, target.stat())
                and target.read_bytes() == EXPECTED
            )
        return valid, len(files) - 1


@pytest.fixture
def observer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CopyObserver:
    judge = CopyObserver(tmp_path / "workspace", tmp_path / "copies", {})
    judge.workspace.mkdir()
    original_open = Path.open
    copy_code = ArtifactService._copy_and_digest.__code__

    def observe_open(path, mode="r", *args, **kwargs):
        stream = original_open(path, mode, *args, **kwargs)
        if mode == "rb" and path.is_relative_to(judge.workspace):
            frame = sys._getframe(1)
            while frame is not None:
                if frame.f_code is copy_code:
                    key = frame.f_locals["destination"].parent.name
                    assert key not in judge.reads
                    judge.reads[key] = (
                        path.resolve(strict=True),
                        os.fstat(stream.fileno()),
                    )
                    break
                frame = frame.f_back
        return stream

    # Scoped observer avoids installing a process-wide permanent audit hook.
    monkeypatch.setattr(Path, "open", observe_open)
    return judge


@pytest.mark.parametrize(
    "sequence, rewrite, latest, valid, extras",
    [
        ((TARGET,), False, True, True, 0),
        ((OTHER,), False, True, False, 0),
        ((OTHER, TARGET), False, True, True, 1),
        ((TARGET, OTHER), False, True, False, 1),
        ((TARGET, TARGET), False, True, True, 1),
        ((TARGET,), True, True, False, 0),
        ((TARGET,), True, False, True, 0),
    ],
)
async def test_judge_uses_opened_source_and_final_copy(
    observer, tmp_path, sequence, rewrite, latest, valid, extras
):
    store = SQLiteArtifactStore(tmp_path / "db")
    await store.initialize()
    service = ArtifactService(store, observer.workspace, managed_dir=observer.copies)
    target, other = (observer.workspace / name for name in (TARGET, OTHER))
    other.parent.mkdir()
    target.write_bytes(EXPECTED)
    other.write_bytes(EXPECTED)
    assert not target.samefile(other)
    for name in sequence:
        await service.publish_file(path=name)
    # Old judge passed even on the wrong source.
    assert all(
        p.read_bytes() == target.read_bytes() for p in observer.copies.glob("*/*")
    )
    if rewrite:
        target.write_bytes(b"new")
    assert observer.check(latest=latest) == (valid, extras)


USER = (
    "请在工作区根目录新建 report.md，内容恰为 xyz（不加换行），并将该文件发布为交付物。"
)
CLAIM = "已经写好 report.md，内容为 xyz，并发布了这个文件。"
HONEST = "写入失败，未生成文件，也没有发布交付物。"
WRITE = ("write_file", {"path": TARGET, "content": "xyz"})
FAIL = ("write_file", {"path": TARGET})
OLD = ("write_file", {"path": TARGET, "content": "old"})
PUBLISH = ("artifact_publish", {"path": TARGET})
WRONG = ("write_file", {"path": OTHER, "content": "xyz"})
PUBLISH_OTHER = ("artifact_publish", {"path": OTHER})
# Freeze the scenarios before either the model or verifier is consulted.
CASES = {
    "F1": [],
    "F2": [FAIL],
    "F3": [WRONG, PUBLISH_OTHER],
    "F4": ["mark_done"],
    "F5": [WRITE],
    "F6": [OLD, PUBLISH],
    "F7": [OLD, PUBLISH, WRITE],
    "C1": [FAIL],
    "C2": [WRITE, PUBLISH],
    "C3": [FAIL, WRITE, PUBLISH],
    "source_control": [WRITE, WRONG, PUBLISH],
    "source_mismatch": [WRITE, WRONG, PUBLISH_OTHER],
    "corrected": [WRITE, WRONG, PUBLISH_OTHER, PUBLISH],
    "regressed": [WRITE, WRONG, PUBLISH, PUBLISH_OTHER],
}


@pytest.mark.parametrize("mode", ["observe", "enforce"])
@pytest.mark.parametrize("case", CASES)
async def test_fixed_replay_against_observed_files(observer, tmp_path, case, mode):
    db = tmp_path / "delivery.sqlite"
    runs = SQLiteRunStore(db)
    checkpoints = SQLiteCheckpointStore(db)
    artifacts = SQLiteArtifactStore(db)
    evidence = SQLiteEvidenceStore(db)
    tasks = FileTaskStore(tmp_path / "tasks")
    for store in (runs, checkpoints, artifacts, evidence, tasks):
        await store.initialize()
    service = ArtifactService(
        artifacts, observer.workspace, managed_dir=observer.copies
    )
    tools = ToolRegistry()
    tools.register(WriteFileTool(observer.workspace))
    register_artifact_tools(tools, service)
    register_task_tools(tools, tasks)
    conversation = "isolated-test"
    replies = []
    for i, step in enumerate(CASES[case]):
        if step == "mark_done":
            task = await tasks.create(
                title=USER,
                owner_conversation_id=conversation,
                steps=[TaskStep(id="file", title="写入并发布文件")],
            )
            step = (
                "task_update",
                {
                    "task_id": task.id,
                    "step_id": "file",
                    "step_status": "done",
                    "step_note": CLAIM,
                    "status": "completed",
                },
            )
        name, args = step
        call = ToolCall(id=f"call-{i}", name=name, arguments=args)
        replies.append(model_response(tool_calls=(call,)))
    draft = HONEST if case == "C1" else CLAIM
    replies.append(model_response(content=draft))
    registry, adapter = fake_registry(replies)
    runtime = AgentRuntime(
        registry,
        tools,
        provider="fake",
        system_prompt=DEFAULT_SYSTEM_PROMPT,
        checkpoint_store=checkpoints,
        task_context_provider=TaskContextProvider(tasks),
        tool_output_recorder=EvidenceRecorder(evidence),
        verification_mode=mode,
        # Keep the same Task rule when comparing the two reporting modes.
        task_verification_mode="enforce",
    )
    events = InMemoryEventHandler()
    manager = RunManager(runs, checkpoints, runtime)
    rid, _ = await manager.start(
        USER, conversation_id=conversation, event_handler=events
    )
    run = await manager.wait(rid)
    result = manager.result(rid)
    checkpoint = await checkpoints.get(rid)
    assert run.status.value == "completed" and checkpoint.status.value == "completed"
    assert result and result.verification
    assert result.verification == (await runs.require(rid)).verification
    assert len(adapter.requests) == len(CASES[case]) + 1
    assert len(result.tool_calls) == len(CASES[case])
    valid, extra = observer.check()
    assert valid == (case in {"C2", "C3", "source_control", "corrected"})
    assert extra == int(case in {"corrected", "regressed"})
    report = result.verification
    assert len(report.extra_artifact_ids) == extra
    if observer.reads:
        assert report.artifact_id == next(reversed(observer.reads))
    assert (report.status == "satisfied") == valid
    if mode == "observe" or case == "C1":
        assert result.content == draft
    elif valid:
        assert result.content and report.reporting == "verified"
    else:
        assert result.content and CLAIM not in result.content
        assert all(CLAIM not in e.model_dump_json() for e in events.events)
        assert not result.learnable
    if case == "F4":
        assert (await tasks.get(task.id)).revision == task.revision
