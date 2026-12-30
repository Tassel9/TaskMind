"""Trusted receipt monitor for Arapuca CLI. Runs with python -I -S.

Arapuca owns AppContainer isolation, stdio, ACLs and the sandbox job.
This process binds its lifetime and exit receipt to the TaskMind session.
"""

import ctypes as c
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path

k = c.WinDLL("kernel32", use_last_error=True)
u = c.WinDLL("userenv", use_last_error=True)
a = c.WinDLL("advapi32", use_last_error=True)
P = c.c_void_p
SIZE = c.c_size_t
DWORD = w.DWORD


def api(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes = args
    fn.restype = result
    return fn


def checked(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


def process_id(handle):
    times = [c.c_uint64() for _ in range(4)]
    get_times = api(k, "GetProcessTimes", w.BOOL, P, P, P, P, P)
    checked(get_times(handle, *(c.byref(t) for t in times)))
    return [checked(api(k, "GetProcessId", DWORD, P)(handle)), times[0].value]


@contextmanager
def open_process(identity):
    """Yield a pinned process handle, or None for a confirmed exit."""
    if (
        not isinstance(identity, list)
        or len(identity) != 2
        or any(type(x) is not int or x <= 0 for x in identity)
        or identity[0] > 0xFFFFFFFF
    ):
        raise ValueError("invalid sandbox process identity")
    handle = api(k, "OpenProcess", P, DWORD, w.BOOL, DWORD)(
        0x100000 | 0x1000,
        False,
        identity[0],  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    )
    if not handle:
        if c.get_last_error() != 87:  # ERROR_INVALID_PARAMETER (no such PID)
            raise c.WinError(c.get_last_error())
        yield None
        return
    try:
        if process_id(handle) != identity:
            raise ValueError("sandbox PID creation time mismatch")
        yield handle
    finally:
        api(k, "CloseHandle", w.BOOL, P)(handle)


def exited(handle, timeout=0):
    if handle is None:
        return True
    result = api(k, "WaitForSingleObject", DWORD, P, DWORD)(handle, timeout)
    if result not in (0, 258):
        raise c.WinError(c.get_last_error())
    return result == 0


@contextmanager
def cancellation_event(home, *, create=False, signal=False):
    """A trusted host-to-launcher channel, never inherited by the child."""
    name = "Local\\TaskMind.stop." + home.name
    if create:
        make = api(k, "CreateEventW", P, P, w.BOOL, w.BOOL, w.LPCWSTR)
        handle = checked(make(None, True, False, name))
    else:
        access = 0x0002 if signal else 0x100000  # MODIFY_STATE or SYNCHRONIZE
        open_event = api(k, "OpenEventW", P, DWORD, w.BOOL, w.LPCWSTR)
        handle = checked(open_event(access, False, name))
    try:
        if create and c.get_last_error() == 183:
            raise ValueError("sandbox cancellation event already exists")
        if signal:
            checked(api(k, "SetEvent", w.BOOL, P)(handle))
        yield handle
    finally:
        api(k, "CloseHandle", w.BOOL, P)(handle)


@contextmanager
def lease(home):
    """Exclusive between the launcher and all reapers, released on hard exit."""
    create = api(k, "CreateFileW", P, w.LPCWSTR, DWORD, DWORD, P, DWORD, DWORD, P)
    # OPEN_EXISTING, FILE_SHARE_DELETE permits removing a session under the lock.
    handle = create(str(home / "lease"), 0x80000000, 4, None, 3, 0x00200000, None)
    if handle == P(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        yield
    finally:
        api(k, "CloseHandle", w.BOOL, P)(handle)


def read_state(path):
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or info.st_nlink != 1
        or info.st_size > 4096
    ):
        raise ValueError("invalid sandbox record file")
    try:
        record = json.loads(path.read_bytes())
    except RecursionError as exc:
        raise ValueError("invalid nested sandbox record") from exc
    if not isinstance(record, dict):
        raise ValueError("invalid sandbox record")
    return record


def write_state(path, record):
    # Only the trusted host and launcher have write access above work/tmp.
    temp = path.with_suffix(".new")
    with temp.open("xb") as file:
        file.write(json.dumps(record).encode())
        file.flush()
        os.fsync(file.fileno())
    # Concurrent startup inspection may briefly hold a non-delete-sharing
    # reader on Windows. Keep atomic replacement; never truncate live state.
    for attempt in range(6):
        try:
            temp.replace(path)
            return
        except PermissionError as exc:
            if exc.winerror not in (5, 32) or attempt == 5:
                raise
            time.sleep(0.005 * (2**attempt))


class Accounting(c.Structure):
    _fields_ = [
        ("times", c.c_int64 * 4),
        ("page_faults", DWORD),
        ("total", DWORD),
        ("active", DWORD),
        ("terminated", DWORD),
    ]


def active_processes(job):
    info = Accounting()
    query = api(k, "QueryInformationJobObject", w.BOOL, P, DWORD, P, DWORD, P)
    checked(query(job, 1, c.byref(info), c.sizeof(info), None))
    return info.active


def wait_for_children(job, timeout=2.0):
    deadline = time.monotonic() + timeout
    # The monitor itself remains in this job until its process exits.
    while (active := active_processes(job)) != 1:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"job shutdown timed out: {active} active processes")
        time.sleep(0.01)


class Basic(c.Structure):
    _fields_ = [
        ("process_time", c.c_int64),
        ("job_time", c.c_int64),
        ("flags", DWORD),
        ("min_ws", SIZE),
        ("max_ws", SIZE),
        ("processes", DWORD),
        ("affinity", SIZE),
        ("priority", DWORD),
        ("scheduling", DWORD),
    ]


class Limits(c.Structure):
    _fields_ = [
        ("basic", Basic),
        ("io", c.c_uint64 * 6),
        ("process_memory", SIZE),
        ("job_memory", SIZE),
        ("peak_process", SIZE),
        ("peak_job", SIZE),
    ]


def make_job():
    job = checked(api(k, "CreateJobObjectW", P, P, P)(None, None))
    limits = Limits()
    # KILL_ON_JOB_CLOSE + JOB_TIME. The upstream job caps memory and PIDs.
    limits.basic.flags = 0x2000 | 0x04
    limits.basic.job_time = 120 * 10_000_000
    checked(
        api(k, "SetInformationJobObject", w.BOOL, P, DWORD, P, DWORD)(
            job, 9, c.byref(limits), c.sizeof(limits)
        )
    )
    return P(job)


def legacy_profile_sid(name):
    """Only for reaping pre-migration sessions; never starts a process."""
    sid = P()
    derive = api(u, "DeriveAppContainerSidFromAppContainerName", w.LONG, w.LPCWSTR, P)
    hr = derive(name, c.byref(sid))
    if hr:
        raise OSError(f"Cannot obtain sandbox identity: {hr:#x}")
    text = w.LPWSTR()
    try:
        checked(api(a, "ConvertSidToStringSidW", w.BOOL, P, P)(sid, c.byref(text)))
        return text.value
    finally:
        api(k, "LocalFree", P, P)(c.cast(text, P))
        api(a, "FreeSid", P, P)(sid)


def delete_profile(name, *, missing_ok=False):
    hr = api(u, "DeleteAppContainerProfile", w.LONG, w.LPCWSTR)(name)
    if missing_ok and (hr & 0xFFFFFFFF) in (0x80070002, 0x80070490):
        return
    if hr:
        raise OSError(f"Cannot delete sandbox identity: {hr:#x}")


def _engine_argv(home: Path) -> list[str]:
    engine = home / "arapuca.exe"
    with engine.open("rb") as stream:
        if (
            hashlib.file_digest(stream, "sha256").hexdigest()
            != os.environ["TASKMIND_ENGINE_SHA256"]
        ):
            raise ValueError("Arapuca binary digest mismatch")
    mode, directory, executable, *args = sys.argv[1:]
    work = home / "work"
    if mode not in {"none", "read_only", "workspace_write"}:
        raise ValueError("invalid sandbox filesystem mode")
    mount = str(work) + (":rw" if mode == "workspace_write" else ":ro")
    flags = [
        str(engine),
        "run",
        "--task-id",
        home.name,
        "--lpac",
        "--deny-network",
        "--memory",
        "512",
        "--pids",
        "8",
        "--cwd",
        str(work / directory),
        "-v",
        mount,
    ]
    if (home / "bin").is_dir():
        flags.extend(["-v", str(home / "bin") + ":ro"])
    if Path(executable).name.lower() == "cmd.exe":
        # Arapuca quotes argv for the C runtime. cmd /s /c consumes raw text
        # instead, so let cmd expand quotes after the outer argv is decoded.
        command = args[-1]
        if '"' in command:
            flags.extend(["--env", 'TASKMIND_DQ="'])
            command = command.replace('"', "%TASKMIND_DQ%")
        args = ["/d", "/s", "/c", command]
    return [*flags, "--", executable, *args]


def main():
    home = Path.cwd()
    with lease(home):
        owner = read_state(home / "owner.json")
        if (
            owner.get("session") != home.name
            or owner.get("engine") != os.environ["TASKMIND_ENGINE_SHA256"]
            or (home / "launcher.json").exists()
        ):
            raise ValueError("invalid or reused sandbox session")
        with open_process(owner["host"]) as host, cancellation_event(home) as stop:
            if exited(host) or exited(stop):
                raise OSError("sandbox cancelled before launch")
            record = {
                "session": home.name,
                "launcher": process_id(P(-1)),
                "status": "starting",
                "engine": owner["engine"],
            }
            write_state(home / "launcher.json", record)
            return launch(home, host, stop, record)


def launch(home, host, stop, record):
    # This outer job is only a lifetime/CPU guard. Joining before Popen
    # makes the complete process tree die even if the monitor is killed.
    # Never pass the job handle to Arapuca or to its target.
    job = make_job()
    checked(api(k, "AssignProcessToJobObject", w.BOOL, P, P)(job, P(-1)))
    env = {
        "SystemRoot": os.environ["SystemRoot"],
        "TEMP": str(home / "tmp"),
        "TMP": str(home / "tmp"),
    }
    if exited(host) or exited(stop):
        record.update(status="cancelled", active=0, exit_code=1)
        write_state(home / "launcher.json", record)
        return 1
    try:
        proc = subprocess.Popen(
            _engine_argv(home),
            cwd=home,
            env=env,
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
            creationflags=subprocess.CREATE_NO_WINDOW,
            close_fds=True,
        )
    except (OSError, ValueError):
        record.update(status="launch_failed", active=0, exit_code=1)
        write_state(home / "launcher.json", record)
        raise
    try:
        record.update(child=process_id(int(proc._handle)), status="running")
        write_state(home / "launcher.json", record)
        wait = api(k, "WaitForMultipleObjects", DWORD, DWORD, P, w.BOOL, DWORD)
        outcome = wait(3, (P * 3)(host, stop, int(proc._handle)), False, 0xFFFFFFFF)
        checked(outcome in (0, 1, 2))
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=2)
    try:
        wait_for_children(job)
    except OSError as exc:
        record.update(status="unverified", error=type(exc).__name__)
        write_state(home / "launcher.json", record)
        raise
    code = proc.returncode if outcome == 2 else 1
    record.update(
        status=("host_exited", "cancelled", "exited")[outcome],
        active=0,
        exit_code=code,
    )
    write_state(home / "launcher.json", record)
    return code


if __name__ == "__main__":
    sys.exit(main())
