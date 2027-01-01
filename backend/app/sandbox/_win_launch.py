"""Windows-only, standalone trusted launcher. Invoked with python -I -S.

The OS applies the low privilege AppContainer token, the handle allow-list
and job membership at CreateProcess time. There is no unsandboxed retry.
"""

import ctypes as c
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


class JobIO(c.Structure):
    _fields_ = [("basic", Accounting), ("counters", c.c_uint64 * 6)]


def written_bytes(job):
    info = JobIO()
    query = api(k, "QueryInformationJobObject", w.BOOL, P, DWORD, P, DWORD, P)
    checked(query(job, 8, c.byref(info), c.sizeof(info), None))
    return info.counters[4]  # IO_COUNTERS.WriteTransferCount


WRITE_LIMIT = 64 * 1024 * 1024


def active_processes(job):
    info = Accounting()
    query = api(k, "QueryInformationJobObject", w.BOOL, P, DWORD, P, DWORD, P)
    checked(query(job, 1, c.byref(info), c.sizeof(info), None))
    return info.active


def terminate_and_drain(job, timeout=2.0):
    checked(api(k, "TerminateJobObject", w.BOOL, P, DWORD)(job, 1))
    deadline = time.monotonic() + timeout
    while (active := active_processes(job)) != 0:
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


def profile_sid(name, *, create=False):
    sid = P()
    if create:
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
    else:
        derive = api(
            u, "DeriveAppContainerSidFromAppContainerName", w.LONG, w.LPCWSTR, P
        )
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


def delete_profile(name):
    hr = api(u, "DeleteAppContainerProfile", w.LONG, w.LPCWSTR)(name)
    if hr:
        raise OSError(f"Cannot delete sandbox identity: {hr:#x}")


def grant(path, sid, access):
    # Host only. The standalone -I -S launcher never imports site packages.
    import win32security as security

    # icacls (OI)(CI)M / RX with SYNCHRONIZE, and low mandatory integrity.
    # SetNamedSecurityInfo propagates inheritable ACEs to existing children.
    mask = {"M": 0x1301BF, "RX": 0x1200A9}[access]
    name = str(path)
    kind = security.SE_FILE_OBJECT
    dacl_info = security.DACL_SECURITY_INFORMATION
    descriptor = security.GetNamedSecurityInfo(name, kind, dacl_info)
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        raise OSError("missing sandbox directory ACL")
    acl.SetEntriesInAcl([{
        "AccessPermissions": mask,
        "AccessMode": security.SET_ACCESS,
        "Inheritance": 3,  # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
        "Trustee": {
            "TrusteeForm": security.TRUSTEE_IS_SID,
            "TrusteeType": security.TRUSTEE_IS_UNKNOWN,
            "Identifier": security.ConvertStringSidToSid(sid),
        },
    }])
    label = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "S:(ML;OICI;NW;;;LW)", security.SDDL_REVISION_1
    )
    security.SetNamedSecurityInfo(
        name, kind, dacl_info | security.LABEL_SECURITY_INFORMATION,
        None, None, acl, label.GetSecurityDescriptorSacl(),
    )


def main():
    home = Path.cwd()
    with lease(home):
        owner = read_state(home / "owner.json")
        if (
            sys.argv[1] != "TaskMind." + home.name
            or owner["profile"] != sys.argv[1]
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
            }
            write_state(home / "launcher.json", record)
            launch(home, host, stop, record)


class Capability(c.Structure):
    _fields_ = [("sid", P), ("attributes", DWORD)]


def script_capabilities():
    # Windows marks selected system registry entries for LPAC registryRead.
    # Interpreters need these during DLL and Winsock initialization. No
    # internet/private-network capability is requested. This single-use
    # launcher retains the SID buffers until the process exits.
    capabilities, groups = c.POINTER(P)(), c.POINTER(P)()
    count, ngroups = DWORD(), DWORD()
    derive = api(
        c.WinDLL("kernelbase", use_last_error=True),
        "DeriveCapabilitySidsFromName", w.BOOL, w.LPCWSTR, P, P, P, P,
    )
    checked(derive(
        "registryRead", c.byref(groups), c.byref(ngroups),
        c.byref(capabilities), c.byref(count),
    ))
    if not count.value:
        raise OSError("script capability unavailable")
    return (Capability * count.value)(
        *(Capability(capabilities[i], 4) for i in range(count.value))
    )


def launch(home, host, stop, record):
    sid = P()
    hr = api(u, "DeriveAppContainerSidFromAppContainerName", w.LONG, w.LPCWSTR, P)(
        sys.argv[1], c.byref(sid)
    )
    if hr:
        raise OSError(f"Cannot open sandbox identity: {hr:#x}")
    job = make_job()
    security = Security(sid=sid)
    if Path(sys.argv[3]) in (home / "bin/python.exe", home / "bin/node.exe"):
        caps = script_capabilities()
        security.capabilities = c.addressof(caps)
        security.count = len(caps)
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
    if exited(host) or exited(stop):
        record.update(status="cancelled", active=active_processes(job), exit_code=1)
        write_state(home / "launcher.json", record)
        raise OSError("sandbox cancelled before child creation")
    if not create(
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
    ):
        error = c.WinError(c.get_last_error())
        record.update(status="launch_failed", active=active_processes(job), exit_code=1)
        write_state(home / "launcher.json", record)
        raise error
    try:
        record.update(child=process_id(info.process), status="running")
        write_state(home / "launcher.json", record)
        wait = api(k, "WaitForMultipleObjects", DWORD, DWORD, P, w.BOOL, DWORD)
        handles = (P * 3)(host, stop, info.process)
        while True:
            outcome = wait(3, handles, False, 100)
            checked(outcome in (0, 1, 2, 0x102))
            if written_bytes(job) > WRITE_LIMIT:
                outcome = 3
                break
            if outcome != 0x102:  # WAIT_TIMEOUT
                break
        result = DWORD(1)
        if outcome == 2:
            get_exit = api(k, "GetExitCodeProcess", w.BOOL, P, P)
            checked(get_exit(info.process, c.byref(result)))
    finally:
        try:
            terminate_and_drain(job)
        except OSError as exc:
            record.update(status="unverified", error=type(exc).__name__)
            write_state(home / "launcher.json", record)
            raise
    if outcome == 2 and written_bytes(job) > WRITE_LIMIT:
        outcome = 3
        result.value = 1
    record.update(
        status=("host_exited", "cancelled", "exited", "write_limit")[outcome],
        active=0,
        exit_code=result.value,
    )
    write_state(home / "launcher.json", record)
    api(k, "ExitProcess", None, DWORD)(result.value)


if __name__ == "__main__":
    main()
