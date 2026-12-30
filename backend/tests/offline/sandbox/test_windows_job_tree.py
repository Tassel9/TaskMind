"""Real Windows Job lifecycle with two same-user processes, outside AppContainer."""

import ctypes as c
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes as w
from pathlib import Path

import pytest

if os.name == "nt":
    from app.sandbox import _win_launch as native

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")


# Wait for the owner's go-ahead *after* assignment to its Job. Both fixtures
# have a short lifetime even if setup fails. No workspace files or network.
_PARENT = """
import subprocess, sys, time
if sys.stdin.readline().strip() != "start":
    sys.exit(1)
with subprocess.Popen(
    [sys.executable, "-I", "-S", "-c",
     "import os,time; print(os.getpid(), flush=True); time.sleep(30)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
) as child:
    assert int(child.stdout.readline()) == child.pid
    print(child.pid, flush=True)
    time.sleep(30)
"""


def _verify_member(job, handle):
    member = w.BOOL()
    check = native.api(native.k, "IsProcessInJob", w.BOOL, native.P, native.P, native.P)
    native.checked(check(handle, job, c.byref(member)))
    assert member.value and not native.exited(handle)
    return native.process_id(handle)


def _owner(home):
    job = native.make_job()
    close = native.api(native.k, "CloseHandle", w.BOOL, native.P)
    # Avoid a venv redirector or extra console hosts inside the measured Job.
    # Both workers inherit this owner's hidden console.
    with subprocess.Popen(
        [sys._base_executable, "-I", "-S", "-c", _PARENT],
        cwd=home,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as parent:
        try:
            assign = native.api(
                native.k, "AssignProcessToJobObject", w.BOOL, native.P, native.P
            )
            handle = int(parent._handle)
            native.checked(assign(job, handle))
            assert native.active_processes(job) == 1
            parent.stdin.write("start\n")
            parent.stdin.flush()
            pid = int(parent.stdout.readline())
            acquire = native.api(
                native.k, "OpenProcess", native.P, w.DWORD, w.BOOL, w.DWORD
            )
            # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
            child = native.checked(acquire(0x101000, False, pid))
            try:
                members = [_verify_member(job, h) for h in (handle, child)]
            finally:
                close(child)
            count = native.active_processes(job)
            assert count == 2, count
            native.write_state(home / "ready.json", dict(members=members, active=count))
            command = sys.stdin.readline().strip()
            if command == "crash":
                # Terminate only this fixture's own launcher. No Python cleanup.
                terminate = native.api(
                    native.k, "TerminateProcess", w.BOOL, native.P, w.DWORD
                )
                native.checked(terminate(native.P(-1), 73))
                raise AssertionError("self-termination returned")
            assert command == "drain"
            native.terminate_and_drain(job)
            print(native.active_processes(job), flush=True)
        finally:
            close(job)
            if parent.poll() is None:
                parent.wait(timeout=5)


@pytest.mark.parametrize("mode", ["drain", "crash"])
def test_same_user_job_reaps_two_live_members(tmp_path, mode):
    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.offline.sandbox.test_windows_job_tree",
            str(tmp_path),
        ],
        cwd=Path(__file__).resolve().parents[3],
        creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as owner:
        try:
            ready = tmp_path / "ready.json"
            deadline = time.monotonic() + 15
            while not ready.exists():
                assert owner.poll() is None, "job owner exited before both members ran"
                assert time.monotonic() < deadline, "timed out waiting for live members"
                time.sleep(0.02)
            record = native.read_state(ready)
            first, second = record["members"]
            assert first[0] != second[0] and record["active"] == 2
            # Pin identities before triggering shutdown. PID reuse cannot pass.
            with (
                native.open_process(first) as parent,
                native.open_process(second) as child,
            ):
                handles = (parent, child)
                assert not any(native.exited(h) for h in handles)
                output, _ = owner.communicate(f"{mode}\n", timeout=10)
                assert owner.returncode == (73 if mode == "crash" else 0)
                if mode == "drain":
                    assert output.strip() == "0"
                exited = sum(native.exited(h, 5000) for h in handles)
                print(
                    json.dumps(
                        dict(
                            scope="same_user_job",
                            mode=mode,
                            live_before=2,
                            exited=exited,
                            active_after=0 if mode == "drain" else None,
                        )
                    )
                )
                assert exited == 2
        finally:
            if owner.poll() is None:
                owner.stdin.close()
                owner.wait(timeout=10)


if __name__ == "__main__":
    _owner(Path(sys.argv[1]))
