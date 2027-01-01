"""Exercise real Windows kernel boundaries, not mock launch flags."""

import asyncio
import ctypes
import os
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.mcp.client import StdioMCPClient
from app.mcp.models import MCPServerConfig
from app.sandbox import SandboxConfig, SandboxPolicyError, SandboxSupervisor
from app.sandbox.windows import activate
from app.tools.builtin.shell import ShellCommandTool

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows native isolation")


@pytest.fixture
def tool(tmp_path):
    return ShellCommandTool(tmp_path, sandbox_supervisor=SandboxSupervisor(tmp_path))


@pytest.fixture
def probe():
    path = os.environ.get("TASKMIND_TEST_PROBE")
    if not path:
        pytest.skip(
            "compile tests/fixtures/sandbox_probe.c and set TASKMIND_TEST_PROBE"
        )
    return str(Path(path).resolve(strict=True))


@contextmanager
def sandbox(root, exe, *args, mode="workspace_write", inputs=()):
    spec = SandboxSupervisor(root).prepare_launch(
        command=exe,
        args=args,
        env={},
        cwd=None,
        config=SandboxConfig(filesystem=mode, network="denied"),
    )
    with activate(spec, root, inputs) as launched:
        yield dict(
            args=[launched.command, *launched.args],
            env=launched.env,
            cwd=launched.cwd,
            stderr=-1,
            stdout=-1,
            stdin=-1,
        )


async def test_approved_snapshot_and_verified_import(tmp_path, tool, monkeypatch):
    monkeypatch.setenv("TASKMIND_PRIVATE_SENTINEL", "must-stay-private")
    (tmp_path / "data.txt").write_bytes(b"payload")
    result = await tool.execute(
        {
            "command": "type data.txt > result.txt & echo extra>scratch.txt & set",
            "input_files": ["data.txt"],
            "output_file": "result.txt",
        }
    )
    assert result["exit_code"] == 0 and result["sandboxed"]
    assert result["backend"] == "windows_appcontainer"
    assert "must-stay-private" not in result["stdout"]
    assert result["output_file"]["path"] == "result.txt"
    assert (tmp_path / "result.txt").read_bytes() == b"payload"
    assert not (tmp_path / "scratch.txt").exists()
    with pytest.raises(SandboxPolicyError):
        await tool.execute(
            {"command": "echo replace>data.txt", "output_file": "data.txt"}
        )
    assert (tmp_path / "data.txt").read_bytes() == b"payload"


async def test_missing_capability_and_real_denials(tmp_path, tool):
    protected = tmp_path / "private.txt"
    protected.write_bytes(b"private-fixture")
    for cmd in [
        f'type "{protected}"',
        f'echo changed>"{protected}"',
        "type private.txt",
    ]:
        result = await tool.execute({"command": cmd})
        assert result["exit_code"] and "private-fixture" not in result["stdout"]
    assert protected.read_bytes() == b"private-fixture"
    for name in [".env", ".git/config", "../private.txt", "name:stream", "NUL"]:
        with pytest.raises(SandboxPolicyError):
            await tool.execute({"command": "echo anything", "input_files": [name]})
    with pytest.raises(SandboxPolicyError):
        await tool.execute(
            {"command": "echo fake>partial.txt & exit 0", "output_file": "absent.txt"}
        )
    assert not (tmp_path / "partial.txt").exists()


def test_read_only_snapshot(tmp_path):
    (tmp_path / "a").write_text("original")
    with sandbox(
        tmp_path,
        os.environ["SystemRoot"] + r"\System32\cmd.exe",
        "type a & echo bad>a",
        mode="read_only",
        inputs=("a",),
    ) as spec:
        p = subprocess.Popen(**spec)
        out, err = p.communicate(timeout=10)
        assert p.returncode != 0 and b"original" in out and err
        assert (Path(spec["cwd"]) / "work" / "a").read_text() == "original"


async def test_concurrent_private_workspaces(tmp_path, tool):
    outputs = await asyncio.gather(
        *(
            tool.execute({"command": f"echo {i} >shared & type shared"})
            for i in range(2, 5)
        )
    )
    assert [r["stdout"].strip() for r in outputs] == ["2", "3", "4"]
    assert not (tmp_path / "shared").exists()


async def test_cancel_never_publishes(tmp_path, tool):
    task = asyncio.create_task(
        tool.execute(
            {
                "command": "echo x>output & for /L %i in (1,1,2147483647) do @rem",
                "output_file": "output",
            }
        )
    )
    await asyncio.sleep(0.4)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("access", ["RX", "M"])
def test_native_grants_match_icacls_including_inheritance(tmp_path, access):
    import uuid

    import win32security as security

    from app.sandbox import _win_launch as native

    sid = native.profile_sid("TaskMind." + uuid.uuid4().hex)
    baseline, candidate = tmp_path / "a", tmp_path / "b"
    for root in baseline, candidate:
        (root / "sub").mkdir(parents=True)
        (root / "sub/old").touch()
    exe = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    for flag, value in (
        ("/grant:r", f"*{sid}:(OI)(CI)({access})"),
        ("/setintegritylevel", "(OI)(CI)L"),
    ):
        subprocess.run([exe, baseline, flag, value, "/Q"], check=True)
    native.grant(candidate, sid, access)
    for root in baseline, candidate:
        (root / "sub/new").touch()

    def descriptor(p):
        flags = security.DACL_SECURITY_INFORMATION | security.LABEL_SECURITY_INFORMATION
        sd = security.GetNamedSecurityInfo(str(p), security.SE_FILE_OBJECT, flags)
        return security.ConvertSecurityDescriptorToStringSecurityDescriptor(
            sd, 1, flags
        )

    for name in (".", "sub", "sub/old", "sub/new"):
        reference = descriptor(baseline / name)
        actual = descriptor(candidate / name)
        # Some icacls versions duplicate the existing inherited SYSTEM,
        # administrators and owner grants as explicit grants. Only remove
        # such a copy when both trees retain the matching inherited grant.
        # On existing descendants either API can produce this duplication.
        for principal in ("SY", "BA", "OW"):
            for flags in ("OICI", ""):
                inherited = f"(A;{flags}ID;FA;;;{principal})"
                explicit = f"(A;{flags};FA;;;{principal})"
                if inherited in reference and inherited in actual:
                    reference = reference.replace(explicit, "")
                    actual = actual.replace(explicit, "")
                    for _ in range(reference.count(inherited) - 1):
                        reference = reference.replace(inherited, "", 1)
                    for _ in range(actual.count(inherited) - 1):
                        actual = actual.replace(inherited, "", 1)
        assert actual == reference


def test_cumulative_writes_stop_job_even_if_child_exits_zero(tmp_path, probe):
    import json

    with sandbox(tmp_path, probe, "write-budget") as spec:
        result = subprocess.run(**spec, timeout=15)
        assert result.returncode != 0
        home = Path(spec["cwd"])
        receipt = json.loads((home / "launcher.json").read_bytes())
        assert receipt["status"] == "write_limit"
        assert receipt["active"] == 0
    assert not home.exists() and not (tmp_path / "scratch").exists()


def test_network_and_token_with_live_positive_control(tmp_path, probe):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = str(listener.getsockname()[1])
        control = subprocess.check_output([probe, port], timeout=10)
        assert b"appcontainer=0" in control and b"connect=0" in control
        listener.accept()[0].close()
        with sandbox(tmp_path, probe, port, mode="none") as spec:
            proc = subprocess.Popen(**spec)
            out, err = proc.communicate(timeout=10)
            assert proc.returncode == 0, err
            assert b"appcontainer=1 job=1 connect=-1" in out
        listener.settimeout(0.15)
        with pytest.raises(TimeoutError):
            listener.accept()


@pytest.mark.parametrize("mode", ["block", "tree"])
def test_abrupt_launcher_death_reaps_all_processes(tmp_path, probe, mode):
    with sandbox(tmp_path, probe, mode) as spec:
        proc = subprocess.Popen(**spec)
        try:
            line = proc.stdout.readline().decode().strip()
            if line == "child_error 5":
                # Some LPAC configurations disallow child creation altogether.
                assert mode == "tree" and proc.wait(timeout=3) == 5
                print("LPAC denied child creation (5), two-level cleanup untested")
                return
            ids = [int(value) for value in line.split()]
            assert len(ids) == (2 if mode == "tree" else 1), line
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = ctypes.c_void_p
            handles = [kernel.OpenProcess(0x100000, 0, pid) for pid in ids]
            assert all(handles)
            proc.kill()
            proc.wait(timeout=5)
            for handle in handles:
                assert kernel.WaitForSingleObject(ctypes.c_void_p(handle), 3000) == 0
                kernel.CloseHandle(ctypes.c_void_p(handle))
            print(f"Confirmed shutdown of {len(handles)} sandbox process(es)")
        finally:
            proc.kill()
            proc.communicate(timeout=5)


async def test_real_stdio_session_restart(tmp_path, probe):
    client = StdioMCPClient(
        MCPServerConfig(
            name="fixture",
            command=probe,
            args=("mcp",),
            sandbox=SandboxConfig(network="denied", filesystem="none"),
        ),
        sandbox_supervisor=SandboxSupervisor(tmp_path),
    )
    for _ in range(2):
        await client.start()
        try:
            assert [t.name for t in await client.list_tools()] == ["ping"]
            assert await client.call_tool("ping", {}) == "pong"
        finally:
            await client.close()


async def test_quotes_chinese_and_space_in_approved_input_and_output(tmp_path, tool):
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


async def test_shell_failure_keeps_diagnostics_and_no_import(tmp_path, tool):
    result = await tool.execute(
        {"command": "echo staged>out.txt & type missing.txt", "output_file": "out.txt"}
    )
    assert result["exit_code"] != 0 and result["stderr"]
    assert not (tmp_path / "out.txt").exists()
