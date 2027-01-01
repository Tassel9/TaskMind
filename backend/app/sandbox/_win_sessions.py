"""Private host records for Windows sandbox cleanup, never command replay."""

import hashlib
import json
import logging
import re
import shutil
import stat
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

import pywintypes
import win32crypt

from . import _win_launch as native
from .errors import SandboxPolicyError

log = logging.getLogger(__name__)
_DESCRIPTION = "TaskMind Windows sandbox owner v1"
_NO_UI = 1  # CRYPTPROTECT_UI_FORBIDDEN


def _directory_id(path: Path) -> list[int]:
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("unsafe sandbox session directory")
    return [info.st_dev, info.st_ino, info.st_birthtime_ns]


def _root() -> Path:
    return Path(tempfile.gettempdir()).resolve() / "TaskMind-sandbox-v1"


def _digest(owner: dict) -> bytes:
    return hashlib.sha256(json.dumps(owner, sort_keys=True).encode()).digest()


def _write_owner(home: Path, owner: dict) -> None:
    # Bind the record to the Windows user even when TEMP is a shared directory.
    proof = win32crypt.CryptProtectData(
        _digest(owner), _DESCRIPTION, None, None, None, _NO_UI
    )
    native.write_state(home / "owner.json", owner | {"proof": proof.hex()})


def _owner(home: Path) -> dict:
    if home.parent != _root() or not re.fullmatch("[a-f0-9]{32}", home.name):
        raise ValueError("unknown sandbox location")
    _directory_id(home.parent)
    identity = _directory_id(home)
    owner = native.read_state(home / "owner.json")
    try:
        proof = bytes.fromhex(owner.pop("proof"))
        verified = win32crypt.CryptUnprotectData(proof, None, None, None, _NO_UI)
    except (KeyError, TypeError, ValueError, pywintypes.error) as exc:
        raise ValueError("unverified sandbox owner") from exc
    if (
        verified != (_DESCRIPTION, _digest(owner))
        or owner.get("session") != home.name
        or owner.get("directory") != identity
        or owner.get("profile") != "TaskMind." + home.name
        or "sid" not in owner
        or "host" not in owner
        or "operation_id" not in owner
    ):
        raise ValueError("sandbox ownership mismatch")
    return owner


@contextmanager
def session(operation_id: str | None):
    root = _root()
    root.mkdir(mode=0o700, exist_ok=True)
    _directory_id(root)
    home = root / uuid.uuid4().hex
    home.mkdir(mode=0o700)
    owner = {
        "session": home.name,
        "directory": _directory_id(home),
        "host": native.process_id(native.P(-1)),
        "operation_id": operation_id,
        "profile": "TaskMind." + home.name,
        "sid": None,
    }
    (home / "lease").touch(exist_ok=False)
    _write_owner(home, owner)
    try:
        with native.cancellation_event(home, create=True):
            yield home
    finally:
        _reap(home, own=True)


def provision(home: Path, *, writable: bool) -> str:
    owner = _owner(home)
    # A crash inside CreateAppContainerProfile leaves ownership uncertain.
    owner["sid"] = "pending"
    _write_owner(home, owner)
    sid = native.profile_sid(owner["profile"], create=True)
    owner["sid"] = sid
    _write_owner(home, owner)
    native.grant(home / "work", sid, "M" if writable else "RX")
    native.grant(home / "tmp", sid, "M")
    if (home / "bin").exists():
        native.grant(home / "bin", sid, "RX")
    return owner["profile"]


def require_completed(work: Path, operation_id: str | None) -> None:
    """Only a matching launcher receipt can authorize reading staged output."""
    home = work.parent
    try:
        owner = _owner(home)
        with native.lease(home):
            result = native.read_state(home / "launcher.json")
            with native.open_process(result["launcher"]) as launcher:
                if (
                    work.name == "work"
                    and result.get("session") == home.name
                    and owner["host"] == native.process_id(native.P(-1))
                    and owner["operation_id"] == operation_id
                    and owner["sid"] == native.profile_sid(owner["profile"])
                    and native.exited(launcher)
                    and result.get("status") == "exited"
                    and result.get("active") == 0
                    and result.get("exit_code") == 0
                ):
                    return
    except (OSError, ValueError, KeyError) as exc:
        raise SandboxPolicyError("cannot verify sandbox job shutdown") from exc
    raise SandboxPolicyError("sandbox job shutdown or success unconfirmed")


def _reap(home: Path, *, own: bool = False) -> str:
    try:
        owner = _owner(home)
        if own:
            if owner["host"] != native.process_id(native.P(-1)):
                raise ValueError("sandbox host changed")
        else:
            with native.open_process(owner["host"]) as host:
                if not native.exited(host):
                    return "active"
        with native.lease(home):
            if _owner(home) != owner:
                raise ValueError("sandbox record changed")
            _cleanup(home, owner)
            return "recovered"
    except (OSError, ValueError, KeyError) as exc:
        if getattr(exc, "winerror", None) == 32:  # Launcher or another reaper.
            return "active"
        log.warning("Sandbox %s retained for verification: %s", home.name, exc)
        return "unverified"


def _cleanup(home: Path, owner: dict) -> None:
    # Never use a recorded path or PID as a deletion/termination target.
    try:
        result = native.read_state(home / "launcher.json")
    except FileNotFoundError:
        result = None  # No child can start before launcher registration.
    if result is not None:
        if result.get("session") != home.name:
            raise ValueError("launcher belongs to another sandbox")
        with native.open_process(result["launcher"]) as launcher:
            if not native.exited(launcher):
                raise ValueError("launcher still running")
        if result["status"] in (
            "exited", "host_exited", "cancelled", "launch_failed", "write_limit"
        ):
            if result.get("active") != 0:
                raise ValueError("job still active")
        elif result["status"] == "running":
            # A forced launcher exit closes its sole KILL_ON_JOB_CLOSE handle.
            # A killed command never gets a synthetic successful import receipt.
            with native.open_process(result["child"]) as child:
                if not native.exited(child, 500):
                    raise ValueError("sandbox child still running")
            log.warning("Sandbox %s exited without a job receipt", home.name)
        else:
            raise ValueError("job shutdown was not confirmed")
    sid = owner["sid"]
    if sid is not None:
        if sid != native.profile_sid(owner["profile"]):
            raise ValueError("unverified AppContainer identity")
        native.delete_profile(owner["profile"])
    shutil.rmtree(home)


def recover() -> dict[str, int]:
    counts = {"recovered": 0, "active": 0, "unverified": 0}
    root = _root()
    try:
        if root.exists():
            _directory_id(root)
            for home in root.iterdir():
                counts[_reap(home)] += 1
    except (ValueError, OSError) as exc:
        log.warning("Cannot inspect sandbox sessions: %s", exc)
        counts["unverified"] += 1
    return counts
