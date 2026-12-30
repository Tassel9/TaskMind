"""Pinned Arapuca release, fail-closed execution and real Windows I/O."""

import hashlib
import io
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from app.sandbox import (
    SandboxConfig,
    SandboxSupervisor,
    SandboxUnavailableError,
    arapuca,
    install_arapuca,
)
from app.sandbox.windows import activate
from app.tools.builtin.shell import ShellCommandTool

windows = pytest.mark.skipif(os.name != "nt", reason="Windows engine")


def test_reject_untrusted_archive_before_install():
    with pytest.raises(ValueError, match="发布包"):
        install_arapuca.install(b"corrupt")


def test_check_inner_executable_before_replace(monkeypatch, tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as bundle:
        bundle.writestr(f"arapuca-{arapuca.VERSION}/arapuca.exe", b"unexpected")
    data = buf.getvalue()
    monkeypatch.setattr(
        install_arapuca, "ARCHIVE_SHA256", hashlib.sha256(data).hexdigest()
    )
    target = tmp_path / "arapuca.exe"
    target.write_bytes(b"existing")
    monkeypatch.setattr(install_arapuca, "binary_path", lambda: target)
    with pytest.raises(ValueError, match="程序"):
        install_arapuca.install(data)
    assert target.read_bytes() == b"existing"


def test_no_path_search_or_automatic_install(monkeypatch, tmp_path):
    missing = tmp_path / "missing" / "arapuca.exe"
    monkeypatch.setattr(arapuca, "binary_path", lambda: missing)
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "arapuca.exe").write_bytes(b"not the pinned engine")
    with pytest.raises(SandboxUnavailableError, match="install_arapuca"):
        arapuca.checked_binary()
    assert not missing.exists()


@windows
@pytest.mark.parametrize("bad", [False, True])
async def test_absent_or_changed_engine_cannot_fall_back_to_host(
    tmp_path, monkeypatch, bad
):
    engine = tmp_path / "engine.exe"
    if bad:
        engine.write_bytes(b"\0" * arapuca.checked_binary().stat().st_size)
    monkeypatch.setattr(arapuca, "binary_path", lambda: engine)
    tool = ShellCommandTool(tmp_path, sandbox_supervisor=SandboxSupervisor(tmp_path))
    with pytest.raises(SandboxUnavailableError, match="install_arapuca"):
        await tool.execute({"command": "echo invalid > result.txt"})
    assert not (tmp_path / "result.txt").exists()


@windows
def test_private_copy_checked_by_monitor_before_dispatch(tmp_path):
    from app.sandbox import _win_launch as native

    spec = SandboxSupervisor(tmp_path).prepare_launch(
        command=os.environ["SystemRoot"] + r"\System32\cmd.exe",
        args=("-c", "echo ran>result.txt"),
        env={},
        cwd=None,
        config=SandboxConfig(network="denied"),
    )
    with activate(spec, tmp_path) as live:
        home = Path(live.cwd)
        (home / "arapuca.exe").write_bytes(b"not an engine")
        result = subprocess.run(
            [live.command, *live.args],
            env=live.env,
            cwd=home,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        assert result.returncode != 0 and b"digest mismatch" in result.stderr
        assert native.read_state(home / "launcher.json")["status"] == "launch_failed"
        assert not (home / "work/result.txt").exists()
    assert not home.exists()


@windows
async def test_quotes_chinese_and_space_in_approved_input_and_output(tmp_path):
    tool = ShellCommandTool(tmp_path, sandbox_supervisor=SandboxSupervisor(tmp_path))
    source, dest = "销售 数据.txt", "任务 结果.txt"
    (tmp_path / source).write_bytes(b"example\r\n")
    result = await tool.execute(
        {
            "command": f'type "{source}" > "{dest}"',
            "input_files": [source],
            "output_file": dest,
        }
    )
    assert result["exit_code"] == 0 and result["stderr"] == ""
    assert (tmp_path / dest).read_bytes() == b"example\r\n"


@windows
async def test_shell_failure_keeps_diagnostics_and_no_import(tmp_path):
    tool = ShellCommandTool(tmp_path, sandbox_supervisor=SandboxSupervisor(tmp_path))
    result = await tool.execute(
        {"command": "echo staged>out.txt & type missing.txt", "output_file": "out.txt"}
    )
    assert result["exit_code"] != 0 and result["stderr"]
    assert not (tmp_path / "out.txt").exists()
