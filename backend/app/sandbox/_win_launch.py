"""Windows-only, standalone trusted launcher. Invoked with python -I -S.

The OS applies the low privilege AppContainer token, the handle allow-list
and job membership at CreateProcess time. There is no unsandboxed retry.
"""

import ctypes as c
import os
import subprocess
import sys
import uuid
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


class Security(c.Structure):
    _fields_ = [("sid", P), ("capabilities", P), ("count", DWORD), ("reserved", DWORD)]


class Startup(c.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("reserved", P),
        ("desktop", P),
        ("title", P),
        ("position_size_and_fill", DWORD * 7),
        ("flags", DWORD),
        ("show", w.WORD),
        ("reserved_len", w.WORD),
        ("reserved_bytes", P),
        ("stdin", P),
        ("stdout", P),
        ("stderr", P),
        ("attributes", P),
    ]


class Process(c.Structure):
    _fields_ = [("process", P), ("thread", P), ("pid", DWORD), ("tid", DWORD)]


def make_job():
    job = checked(api(k, "CreateJobObjectW", P, P, P)(None, None))
    limits = Limits()
    # KILL_ON_JOB_CLOSE, JOB_MEMORY, ACTIVE_PROCESS, JOB_TIME
    limits.basic.flags = 0x2000 | 0x200 | 0x08 | 0x04
    limits.basic.job_time = 120 * 10_000_000
    limits.basic.processes = 8
    limits.job_memory = 512 * 1024 * 1024
    checked(
        api(k, "SetInformationJobObject", w.BOOL, P, DWORD, P, DWORD)(
            job, 9, c.byref(limits), c.sizeof(limits)
        )
    )
    return P(job)


@contextmanager
def profile(home, *, writable):
    name = "TaskMind." + uuid.uuid4().hex
    sid = P()
    hr = api(
        u,
        "CreateAppContainerProfile",
        w.LONG,
        w.LPCWSTR,
        w.LPCWSTR,
        w.LPCWSTR,
        P,
        DWORD,
        P,
    )(name, name, name, None, 0, c.byref(sid))
    if hr:
        raise OSError(f"Cannot create sandbox identity: {hr:#x}")
    text = w.LPWSTR()
    try:
        checked(api(a, "ConvertSidToStringSidW", w.BOOL, P, P)(sid, c.byref(text)))
        grant(home / "work", text.value, "M" if writable else "RX")
        grant(home / "tmp", text.value, "M")
        if (home / "bin").exists():
            grant(home / "bin", text.value, "RX")
        yield name
    finally:
        api(k, "LocalFree", P, P)(c.cast(text, P))
        api(a, "FreeSid", P, P)(sid)
        hr = api(u, "DeleteAppContainerProfile", w.LONG, w.LPCWSTR)(name)
        if hr:
            raise OSError(f"Cannot delete sandbox identity: {hr:#x}")


def grant(path, sid, access):
    # Only the private staging directories created for this launch are changed.
    acl = os.path.join(os.environ["SystemRoot"], "System32", "icacls.exe")
    for option, policy in (
        ("/grant:r", f"*{sid}:(OI)(CI)({access})"),
        ("/setintegritylevel", "(OI)(CI)L"),
    ):
        subprocess.run(
            [acl, str(path), option, policy, "/Q"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )


def main():
    home = Path.cwd()
    if not sys.argv[1].startswith("TaskMind."):
        raise ValueError("sandbox profile required")
    sid = P()
    hr = api(u, "DeriveAppContainerSidFromAppContainerName", w.LONG, w.LPCWSTR, P)(
        sys.argv[1], c.byref(sid)
    )
    if hr:
        raise OSError(f"Cannot open sandbox identity: {hr:#x}")
    job = make_job()
    security = Security(sid=sid)
    low_privilege = DWORD(1)
    handles = (P * 3)()
    current = P(-1)
    duplicate = api(k, "DuplicateHandle", w.BOOL, P, P, P, P, DWORD, w.BOOL, DWORD)
    for i, code in enumerate((-10, -11, -12)):
        original = api(k, "GetStdHandle", P, DWORD)(code)
        handle = P()
        checked(duplicate(current, original, current, c.byref(handle), 0, True, 2))
        handles[i] = handle.value

    attributes = [
        (0x20009, security),  # SECURITY_CAPABILITIES (no network)
        (0x2000F, low_privilege),  # ALL_APPLICATION_PACKAGES_POLICY opt out
        (0x20002, handles),  # HANDLE_LIST
        (0x2000D, job),  # JOB_LIST
    ]
    init = api(k, "InitializeProcThreadAttributeList", w.BOOL, P, DWORD, DWORD, P)
    size = SIZE()
    init(None, len(attributes), 0, c.byref(size))
    buf = c.create_string_buffer(size.value)
    checked(init(buf, len(attributes), 0, c.byref(size)))
    update = api(k, "UpdateProcThreadAttribute", w.BOOL, P, DWORD, SIZE, P, SIZE, P, P)
    for attr, value in attributes:
        checked(update(buf, 0, attr, c.byref(value), c.sizeof(value), None, None))
    startup = Startup(cb=c.sizeof(Startup), flags=0x100, attributes=c.addressof(buf))
    startup.stdin, startup.stdout, startup.stderr = handles
    info = Process()
    cwd = home / "work" / sys.argv[2]
    executable, *args = sys.argv[3:]
    command = subprocess.list2cmdline([executable, *args])
    if Path(executable).name.lower() == "cmd.exe":
        command = subprocess.list2cmdline([executable]) + ' /d /s /c "' + args[-1] + '"'
    system = os.environ["SystemRoot"]
    env = {
        "USERPROFILE": str(home / "tmp"),
        "APPDATA": str(home / "tmp"),
        "LOCALAPPDATA": str(home / "tmp"),
        "SystemRoot": system,
        "WINDIR": system,
        "PATH": str(Path(system) / "System32"),
        "TEMP": str(home / "tmp"),
        "TMP": str(home / "tmp"),
    }
    block = c.create_unicode_buffer(
        "\0".join(f"{x}={y}" for x, y in sorted(env.items())) + "\0"
    )
    create = api(
        k,
        "CreateProcessW",
        w.BOOL,
        w.LPCWSTR,
        P,
        P,
        P,
        w.BOOL,
        DWORD,
        P,
        w.LPCWSTR,
        P,
        P,
    )
    checked(
        create(
            executable,
            c.create_unicode_buffer(command),
            None,
            None,
            True,
            0x08080400,
            block,
            str(cwd),
            c.byref(startup),
            c.byref(info),
        )
    )
    checked(
        api(k, "WaitForSingleObject", DWORD, P, DWORD)(info.process, 0xFFFFFFFF) == 0
    )
    result = DWORD()
    checked(api(k, "GetExitCodeProcess", w.BOOL, P, P)(info.process, c.byref(result)))
    checked(api(k, "TerminateJobObject", w.BOOL, P, DWORD)(job, 1))
    api(k, "ExitProcess", None, DWORD)(result.value)


if __name__ == "__main__":
    main()
