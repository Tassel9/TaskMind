"""Native Windows session lifecycle and output authorization."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.sandbox import SandboxConfig, SandboxPolicyError, SandboxSupervisor
from app.sandbox.authorization import describe_execution, dispatch_scope
from app.sandbox.windows import (
    activate,
    checked_file,
    collect_output,
    is_protected_output,
    recover_orphaned_sessions,
)
from app.tools.builtin.shell import ShellCommandTool

if os.name == "nt":
    from app.sandbox import _win_launch as native
    from app.sandbox import _win_sessions as sessions

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows native isolation")


@pytest.fixture(autouse=True)
def private_temp(tmp_path, monkeypatch):
    # Recovery tests must never enumerate real application sessions.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


@pytest.fixture
def probe():
    path = os.environ.get("TASKMIND_TEST_PROBE")
    if not path:
        pytest.skip("set TASKMIND_TEST_PROBE to the compiled sandbox_probe.c")
    return str(Path(path).resolve(strict=True))


def _prepare(root, command, *args, inputs=()):
    config = SandboxConfig(network="denied", input_files=inputs)
    spec = SandboxSupervisor(root).prepare_launch(
        command=command, args=args, env={}, cwd=None, config=config
    )
    return spec, describe_execution(spec, root, config, {}, configuration={})


@contextmanager
def _running(root, command, argument):
    spec, execution = _prepare(root, command, argument)
    with dispatch_scope(execution, "test-operation"), activate(spec, root) as launch:
        with subprocess.Popen(
            [launch.command, *launch.args],
            env=launch.env,
            cwd=launch.cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ) as proc:
            try:
                yield Path(launch.cwd), proc
            finally:
                proc.kill()
                proc.communicate(timeout=10)


@pytest.mark.parametrize(
    "name",
    [
        ".VSCODE/tasks.json",
        ".IDEA/workspace.xml",
        r"docs\AGENTS.md",
        ".MCP.json",
        "project.code-workspace",
        "sub/.codex/config.toml",
        ".claude/settings.local.json",
        ".cursor/rules/auto.mdc",
    ],
)
def test_automatic_configuration_is_not_an_ordinary_output(tmp_path, name):
    assert is_protected_output(name)
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(SandboxPolicyError, match="protected"):
        checked_file(tmp_path, name, new=True)
    path.write_bytes(b"explicitly named input")
    assert checked_file(tmp_path, name) == path
    assert not is_protected_output("docs/agents.md.txt")


@pytest.mark.parametrize("change", ["launch", "input", "program"])
def test_changed_launch_or_staging_refused_before_start(tmp_path, probe, change):
    program = tmp_path / "tool.exe"
    program.write_bytes(Path(probe).read_bytes())
    data = tmp_path / "input"
    data.write_bytes(b"before")
    spec, execution = _prepare(tmp_path, str(program), "mcp", inputs=("input",))
    if change == "launch":
        spec = spec.model_copy(update={"args": (*spec.args, "new")})
    else:
        (data if change == "input" else program).write_bytes(b"changed")
    with (
        dispatch_scope(execution, "blocked"),
        pytest.raises(SandboxPolicyError, match="changed after approval"),
    ):
        with activate(spec, tmp_path, ("input",)):
            pytest.fail("unexpected launch")
    assert not sessions._root().exists() or not list(sessions._root().iterdir())


def test_job_timeout_is_bounded(monkeypatch):
    job = native.make_job()
    try:
        assert native.active_processes(job) == 0
        monkeypatch.setattr(native, "active_processes", lambda _: 2)
        with pytest.raises(TimeoutError, match="2 active processes"):
            native.terminate_and_drain(job, timeout=0)
    finally:
        native.k.CloseHandle(job)


def test_record_update_retries_a_concurrent_windows_reader(tmp_path, monkeypatch):
    path = tmp_path / "owner.json"
    native.write_state(path, {"state": "initial"})
    with path.open("rb") as reader:

        def release_reader(_):
            assert json.load(reader) == {"state": "initial"}
            reader.close()

        monkeypatch.setattr(native.time, "sleep", release_reader)
        native.write_state(path, {"state": "ready"})
        assert reader.closed
    assert native.read_state(path) == {"state": "ready"}


async def test_only_matching_completed_job_allows_import(tmp_path):
    command = os.environ["SystemRoot"] + r"\System32\cmd.exe"
    with _running(tmp_path, command, "echo done>result.txt") as (home, proc):
        _, error = proc.communicate(timeout=10)
        assert proc.returncode == 0, error
        work = home / "work"
        owner = native.read_state(home / "owner.json")
        assert owner["operation_id"] == "test-operation"
        record = home / "launcher.json"
        receipt = native.read_state(record)
        assert receipt["launcher"][0] == proc.pid
        assert receipt["status"] == "exited" and receipt["active"] == 0
        with dispatch_scope(None, "other"), pytest.raises(SandboxPolicyError):
            await collect_output(work, tmp_path, "result.txt", {})
        try:
            for changes in ({"active": 1}, {"status": "unverified"}, {"exit_code": 1}):
                native.write_state(record, receipt | changes)
                with pytest.raises(SandboxPolicyError):
                    await collect_output(work, tmp_path, "result.txt", {})
                assert not (tmp_path / "result.txt").exists()
        finally:
            native.write_state(record, receipt)
        await collect_output(work, tmp_path, "result.txt", {})
        assert (tmp_path / "result.txt").read_bytes().strip() == b"done"
    assert not home.exists()


@pytest.mark.parametrize("mode", ["cancel", "timeout", "double-cancel"])
async def test_interruption_after_output_does_not_publish(tmp_path, mode, monkeypatch):
    receipts = []
    cleanup = sessions._cleanup
    stopping = asyncio.Event()

    def observe(home, owner):
        receipts.append(native.read_state(home / "launcher.json"))
        cleanup(home, owner)

    async def delayed_stop(*args):
        stopping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sessions, "_cleanup", observe)
    if mode == "double-cancel":
        monkeypatch.setattr("app.tools.builtin.shell.stop_launcher", delayed_stop)
    tool = ShellCommandTool(tmp_path, sandbox_supervisor=SandboxSupervisor(tmp_path))
    task = asyncio.create_task(
        tool.execute(
            {
                "command": "echo staged>out & for /L %i in (1,1,2147483647) do @rem",
                "output_file": "out",
                "timeout_seconds": 1.5 if mode == "timeout" else 10,
            }
        )
    )
    async with asyncio.timeout(10):
        while True:
            if task.done():
                pytest.fail(f"shell exited early: {task.result()}")
            # The child can write out before the launcher publishes its PID.
            if paths := list(sessions._root().glob("*/work/out")):
                home = paths[0].parent.parent
                record = native.read_state(home / "launcher.json")
                if record["status"] != "starting":
                    assert record["status"] == "running", record
                    break
            await asyncio.sleep(0.01)
    with native.open_process(record["child"]) as child:
        assert not native.exited(child)
        if mode != "timeout":
            task.cancel()
            if mode == "double-cancel":
                await asyncio.wait_for(stopping.wait(), timeout=2)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task)["timed_out"]
        assert native.exited(child, 3000)
    (receipt,) = receipts
    if mode != "double-cancel":
        assert receipt["status"] == "cancelled" and receipt["active"] == 0
    assert not (tmp_path / "out").exists() and not home.exists()


async def test_cancellation_when_import_is_staged_stops_before_commit(tmp_path):
    class Store:
        async def stage_import(self, operation_id, *args):
            assert operation_id == "test-operation"
            asyncio.current_task().cancel()

    command = os.environ["SystemRoot"] + r"\System32\cmd.exe"
    with _running(tmp_path, command, "echo done>result.txt") as (home, proc):
        proc.communicate(timeout=10)
        metadata = {"operation_store": Store(), "operation_id": "test-operation"}
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(
                collect_output(home / "work", tmp_path, "result.txt", metadata)
            )
    assert not (tmp_path / "result.txt").exists()


def _child(root, *args):
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.offline.sandbox.test_windows_sessions",
            str(root),
            *args,
        ],
        cwd=Path(__file__).resolve().parents[3],
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
    )


def test_host_crash_and_concurrent_recovery(tmp_path, probe):
    with _child(tmp_path, probe) as host:
        try:
            line = host.stdout.readline()
            assert line, host.stderr.read()
            pid, path = json.loads(line)
            home = Path(path)
            owner = native.read_state(home / "owner.json")
            run = native.read_state(home / "launcher.json")
            # venv may put a redirector between Popen and the Python process.
            assert owner["host"][0] == pid
            assert run["status"] == "running"
            assert recover_orphaned_sessions() == {
                "active": 1,
                "recovered": 0,
                "unverified": 0,
            }
            with (
                native.open_process(run["launcher"]) as launcher,
                native.open_process(run["child"]) as child,
            ):
                assert not native.exited(launcher) and not native.exited(child)
                host.stdin.write("crash\n")
                host.stdin.flush()
                assert host.wait(timeout=5) == 73
                assert native.exited(launcher, 5000)
                assert native.exited(child, 3000)
        finally:
            host.kill()
    receipt = native.read_state(home / "launcher.json")
    assert receipt["status"] == "host_exited" and receipt["active"] == 0
    with _child(tmp_path) as first, _child(tmp_path) as second:
        try:
            for worker in (first, second):
                assert worker.stdout.readline().strip() == "ready"
            for worker in (first, second):
                worker.stdin.write("go\n")
                worker.stdin.flush()
            results = [worker.communicate(timeout=10) for worker in (first, second)]
            assert first.returncode == second.returncode == 0, results
            assert sum(json.loads(out)["recovered"] for out, _ in results) == 1
        finally:
            first.kill()
            second.kill()
    assert not home.exists()
    assert recover_orphaned_sessions() == {
        "active": 0,
        "recovered": 0,
        "unverified": 0,
    }


def test_unverified_sessions_remain_untouched(tmp_path):
    with sessions.session("fixture") as home:
        record = home / "owner.json"
        owner = sessions._owner(home)
        marker = home / "private-file"
        marker.write_bytes(b"untouched")
        host_pid, created = owner["host"]
        try:
            native.write_state(record, native.read_state(record) | {"proof": "0000"})
            assert recover_orphaned_sessions()["unverified"] == 1
            assert marker.read_bytes() == b"untouched"
            for changes in (
                {"host": [host_pid, created + 1]},
                {"directory": [1, 2, 3]},
                {"profile": "TaskMind.unrelated"},
            ):
                sessions._write_owner(home, owner | changes)
                assert recover_orphaned_sessions()["unverified"] == 1
                assert marker.read_bytes() == b"untouched"
        finally:
            sessions._write_owner(home, owner)


if __name__ == "__main__":
    root = Path(sys.argv[1])
    tempfile.tempdir = str(root)
    if len(sys.argv) == 3:
        with _running(root, sys.argv[2], "block") as (home, process):
            assert int(process.stdout.readline()) > 0
            print(json.dumps([os.getpid(), str(home)]), flush=True)
            assert input() == "crash"
            os._exit(73)  # Bypass the host context manager and atexit hooks.
    else:
        print("ready", flush=True)
        assert input() == "go"
        print(json.dumps(recover_orphaned_sessions()))
