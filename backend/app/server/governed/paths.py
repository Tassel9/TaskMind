"""Validate local server paths before opening SQLite stores or creating data."""

import os
import stat
from pathlib import Path


def local_path(path: Path) -> Path:
    path = Path(path).expanduser().absolute()
    if path.drive.startswith("\\\\") or path.resolve() != path:
        raise ValueError("use a local directory without redirects")
    return path


def regular_file(path: Path, *, sqlite_sidecar: bool = False) -> None:
    info = path.lstat()
    if sqlite_sidecar and info.st_nlink == 0 and stat.S_ISREG(info.st_mode):
        # SQLite can unlink a rollback journal while Linux is collecting stat
        # fields. Revalidate the current entry once, including any replacement.
        info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("unexpected link or special file")


def check_database(path: Path) -> None:
    path = local_path(path)
    # SQLite may open an existing journal or shared memory file along with
    # the main database. The process ownership lock is also a SQLite file.
    for suffix in ("", ".owner.lock", "-journal", "-wal", "-shm"):
        try:
            regular_file(
                path.with_name(path.name + suffix),
                sqlite_sidecar=suffix in ("-journal", "-wal", "-shm"),
            )
        except FileNotFoundError:
            pass


def private_directory(path: Path, *, exist_ok: bool = False) -> None:
    """Apply private ACLs to new directories only, before storing any data."""
    path = local_path(path)
    try:
        path.mkdir(mode=0o700, parents=exist_ok)
    except FileExistsError:
        if exist_ok and path.is_dir():
            return
        raise
    if os.name == "nt":
        import ntsecuritycon as rights
        import win32api
        import win32security as sec

        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), rights.TOKEN_QUERY)
        try:
            sid = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        acl = sec.ACL()
        flags = sec.OBJECT_INHERIT_ACE | sec.CONTAINER_INHERIT_ACE
        acl.AddAccessAllowedAceEx(sec.ACL_REVISION, flags, rights.FILE_ALL_ACCESS, sid)
        sec.SetNamedSecurityInfo(
            str(path),
            sec.SE_FILE_OBJECT,
            sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            acl,
            None,
        )
