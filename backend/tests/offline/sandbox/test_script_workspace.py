"""Real AppContainer runs with synthetic scripts and throwaway workspaces."""

import os
import socket
import zipfile
from pathlib import Path

import pytest

from app.run_scope import RunScope, current_run_scope
from app.sandbox import SandboxPolicyError, SandboxSupervisor, runtimes, snapshots
from app.sandbox.authorization import dispatch_scope
from app.tools.builtin.shell import ShellCommandTool

windows = pytest.mark.skipif(os.name != "nt", reason="Windows AppContainer")


@pytest.fixture
def run(tmp_path):
    scope = RunScope(None, run_id="synthetic")
    token = current_run_scope.set(scope)
    try:
        yield ShellCommandTool(tmp_path, sandbox_supervisor=SandboxSupervisor(tmp_path))
    finally:
        current_run_scope.reset(token)


async def execute(tool, **args):
    info = tool.execution_info(args)
    assert info.sandboxed and info.network == "denied"
    with dispatch_scope(info, "operation"):
        return await tool.execute(args)


def test_snapshots_are_scoped_to_workspace_and_attempt(tmp_path, run):
    files = (("foo", b"one"),)
    key = snapshots.save(tmp_path, files)["id"]
    assert snapshots.load(tmp_path, key) == files
    with pytest.raises(SandboxPolicyError):
        snapshots.load(tmp_path / "other", key)
    parent = current_run_scope.get()
    for scope in (
        None,
        RunScope(parent, run_id="child"),
        RunScope(None, run_id="synthetic"),
    ):
        token = current_run_scope.set(scope)
        try:
            with pytest.raises(SandboxPolicyError):
                snapshots.load(tmp_path, key)
        finally:
            current_run_scope.reset(token)
    for i in range(15):
        snapshots.save(tmp_path, (("foo", str(i).encode()),))
    assert snapshots.save(tmp_path, files)["id"] == key
    with pytest.raises(SandboxPolicyError, match="budget"):
        snapshots.save(tmp_path, (("foo", b"overflow"),))


@pytest.mark.parametrize(
    "bad",
    [
        ["../out"],
        ["a", "A"],
        ["x:stream"],
        [".env"],
        [".vscode/x"],
        ["out"] * 33,
        [],
        ["/outside"],
        ["."],
        ["a/../../out"],
    ],
)
def test_snapshot_names_rejected(bad):
    with pytest.raises(SandboxPolicyError):
        snapshots.names(bad)


def test_embedded_stdlib_keeps_only_selected_bytecode(tmp_path):
    allowed = ["encodings/__init__.pyc", "json/decoder.pyc", "csv.pyc"]
    denied = [
        "sitecustomize.pyc", "extra.pth", "usercustomize.pyc", "extra.pyc",
        "encodings/../../csv.pyc", "json/extra.pyd", "/csv.pyc", "json/.pyc",
        "Lib/site-packages/unrelated.pyc", "importlib/nested/other.pyc",
    ]
    with zipfile.ZipFile(tmp_path / "python313.zip", "w") as archive:
        for name in allowed + denied:
            archive.writestr(name, name.encode())
    assert dict(runtimes._stdlib(tmp_path, "python313")) == {
        name: name.encode() for name in allowed
    }


def test_full_installation_uses_standard_library_directory(tmp_path):
    library = tmp_path / "Lib" / "encodings"
    library.mkdir(parents=True)
    (library / "__init__.py").write_bytes(b"source")
    (tmp_path / "python313.zip").write_bytes(b"unrelated")
    assert dict(runtimes._stdlib(tmp_path, "python313")) == {
        "encodings/__init__.py": b"source"
    }


@windows
async def test_python_branches_and_atomic_bundle(tmp_path, run, monkeypatch):
    monkeypatch.setenv("TASKMIND_FIXTURE", "private")
    (tmp_path / "data.csv").write_text("foo,1\nbar,2\n")
    (tmp_path / "unlisted.txt").write_text("private")
    code = (
        "import csv,json,os,sys\n"
        "assert 'TASKMIND_FIXTURE' not in os.environ\n"
        "assert not os.path.exists('unlisted.txt')\n"
        "assert sys.flags.isolated and sys.flags.no_site\n"
        "rows=list(csv.reader(open('data.csv')))\n"
        "open('count.json','w').write(json.dumps(len(rows)))\n"
        "print('行数',len(rows))"
    )
    result = await execute(
        run,
        runtime="python",
        command=code,
        input_files=["data.csv"],
        save_files=["count.json"],
    )
    assert result["exit_code"] == 0 and result["stdout"].strip() == "行数 2"
    key = result["snapshot"]["id"]
    assert not (tmp_path / "count.json").exists()
    for letter in ("A", "B"):
        args = {
            "command": f"type count.json > result & echo {letter}> count.json",
            "resume_snapshot": key,
            "bundle_files": ["count.json", "result"],
            "output_file": f"{letter}.zip",
        }
        assert run.execution_info(args).snapshot_inputs[0].path == "count.json"
        result = await execute(run, **args)
        assert result["exit_code"] == 0
        with zipfile.ZipFile(tmp_path / f"{letter}.zip") as zf:
            assert zf.namelist() == ["count.json", "result"]
            assert zf.read("result") == b"2"
            assert zf.read("count.json").strip() == letter.encode()
    with pytest.raises(SandboxPolicyError):
        await execute(run, **args)
    assert not (tmp_path / "result").exists()


@windows
async def test_node_cannot_connect_or_read_workspace(tmp_path, run, monkeypatch):
    import json

    if not (Path(os.environ["ProgramFiles"]) / "nodejs/node.exe").is_file():
        pytest.skip("requires installed Node.js")
    monkeypatch.setenv("TASKMIND_FIXTURE", "private")
    secret = tmp_path / "unlisted.txt"
    secret.write_bytes(b"private")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        address = listener.getsockname()
        with socket.create_connection(address, timeout=2):
            listener.accept()[0].close()
        code = (
            "const fs=require('fs');"
            f"if(fs.existsSync({json.dumps(str(secret))})) process.exit(5);"
            "if(process.env.TASKMIND_FIXTURE) process.exit(6);"
            f"const c=require('net').connect({address[1]},'127.0.0.1');"
            "c.on('connect',()=>process.exit(7));"
            "c.on('error',()=>console.log('已拒绝'));"
        )
        result = await execute(run, runtime="node", command=code)
        assert result["exit_code"] == 0 and result["stdout"].strip() == "已拒绝"
        listener.settimeout(0.1)
        with pytest.raises(TimeoutError):
            listener.accept()


@windows
async def test_read_only_missing_output_and_invalid_runtime(tmp_path, run):
    (tmp_path / "input").write_bytes(b"keep")
    result = await execute(
        run,
        command="type input & echo changed>input",
        access="read_only",
        input_files=["input"],
    )
    assert result["exit_code"] and "keep" in result["stdout"]
    assert (tmp_path / "input").read_bytes() == b"keep"
    for params in (
        {"access": "host"},
        {"access": "read_only", "output_file": "out"},
        {"save_files": ["file"], "output_file": "out"},
        {"bundle_files": ["ok", "missing"], "output_file": "files.zip"},
        {"bundle_files": ["ok"], "output_file": "out.exe"},
        {"resume_snapshot": "missing"},
    ):
        with pytest.raises(SandboxPolicyError):
            await execute(run, command="echo ok>ok", **params)
    assert set(tmp_path.iterdir()) == {tmp_path / "input"}
