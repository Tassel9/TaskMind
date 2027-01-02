"""Offline single-node snapshots and explicit, account-bound document import."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import warnings
from contextlib import closing, contextmanager
from pathlib import Path

from app.artifact import ArtifactService, SQLiteArtifactStore
from app.run.ownership import DatabaseInUseError, DatabaseOwner

from .database import postgres
from .device import _snapshot
from .identity import AuthenticationError, IdentityStore
from .journal import WORKER_RESULTS_SCHEMA, Journal
from .paths import check_database, local_path, private_directory, regular_file

_ACCOUNTS = "accounts.sqlite3"
_SNAPSHOT = "accounts.snapshot"
_MANIFEST = "manifest.json"
_JOBS = {"ready", "queued", "reserving", "waiting_device", "running", "publishing"}


@contextmanager
def _exclusive(root: Path, *, restore: bool = False):
    path = root / _ACCOUNTS
    if not restore:
        regular_file(path)
    check_database(path)
    owner = DatabaseOwner(path)
    owner.acquire()
    try:
        yield
    finally:
        owner.release()


def _entries(root: Path):
    # Report inaccessible directories. A partial traversal cannot be a backup.
    for path in root.iterdir():
        info = path.lstat()
        if (
            path.resolve() != path
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("unexpected redirected path")
        if stat.S_ISDIR(info.st_mode):
            yield from _entries(path)
        else:
            regular_file(path)
            yield path


def _files(root: Path) -> dict[str, Path]:
    """Only the account registry and owned workspaces belong in a snapshot."""
    found = {}
    for path in _entries(root):
        rel = path.relative_to(root)
        if len(rel.parts) == 1 and rel.name in {_ACCOUNTS, _SNAPSHOT}:
            if _SNAPSHOT in found:
                raise ValueError("ambiguous registry")
            found[_SNAPSHOT] = path
        elif len(rel.parts) >= 3 and rel.parts[0] == "spaces":
            if not re.fullmatch("[a-f0-9]{32}", rel.parts[1]):
                raise ValueError("unrecognized workspace")
            if len(rel.parts) == 3:
                if rel.name not in {"workspace.db", "devices.sqlite3"}:
                    continue  # SQLite WAL and rollback journals belong to SQLite.
            elif rel.parts[2] not in {"tasks", "files", "artifacts"}:
                raise ValueError("unrecognized workspace contents")
            found[rel.as_posix()] = path
    return found


def _check_owners(files: dict[str, Path]) -> None:
    registry = files[_SNAPSHOT]
    # A snapshot is a standalone SQLite copy. Never apply sidecars found in
    # the backup directory. The source registry may still have committed WAL.
    suffix = "?mode=ro" if registry.name == _ACCOUNTS else "?mode=ro&immutable=1"
    with closing(sqlite3.connect(registry.as_uri() + suffix, uri=True)) as db:
        if not db.execute("SELECT 1 FROM users WHERE is_admin=1 LIMIT 1").fetchone():
            raise ValueError("server is not initialized")
        owned = {row[0] for row in db.execute("SELECT workspace_id FROM users")}
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='teams'"
        ).fetchone():
            owned.update(row[0] for row in db.execute("SELECT workspace_id FROM teams"))
    if any(Path(key).parts[1] not in owned for key in files if key != _SNAPSHOT):
        raise ValueError("workspace has no registered owner")


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _digests(root: Path) -> dict[str, str]:
    return {key: _hash(file) for key, file in _files(root).items()}


def _check(db: sqlite3.Connection) -> None:
    if (
        db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ValueError("database validation failed")


def _is_db(key: str) -> bool:
    return key == _SNAPSHOT or len(Path(key).parts) == 3


def _new_target(source: Path, destination: Path) -> None:
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError("choose an independent target")
    private_directory(destination)


def backup(data_dir: Path, backup_dir: Path) -> None:
    source, target = local_path(data_dir), local_path(backup_dir)
    if postgres(source / _ACCOUNTS):
        raise ValueError(
            "Use a PostgreSQL backup of the entire database and cluster.json"
        )
    with _exclusive(source):
        files = _files(source)
        if files.get(_SNAPSHOT) != source / _ACCOUNTS:
            raise ValueError("missing registry")
        _check_owners(files)
        _new_target(source, target)
        for key, file in files.items():
            copy = target / key
            copy.parent.mkdir(parents=True, exist_ok=True)
            if _is_db(key):
                # Include committed WAL rows without copying live sidecars.
                with (
                    closing(
                        sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)
                    ) as db,
                    closing(sqlite3.connect(copy)) as dest,
                ):
                    db.backup(dest)
                    dest.execute("PRAGMA journal_mode=DELETE")
                    _check(dest)
            else:
                shutil.copyfile(file, copy)
                if _hash(copy) != _hash(file):
                    raise ValueError("copy verification failed")
        contents = _digests(target)
        if contents.keys() != files.keys():
            raise ValueError("incomplete snapshot")
        manifest = {"format": 1, "files": contents}
        (target / _MANIFEST).write_text(json.dumps(manifest), encoding="utf8")


def _sanitize(path: Path) -> int:
    """An old snapshot cannot authorize new sessions, dispatches or device reads."""
    reviews = 0
    with closing(sqlite3.connect(path)) as db, db:
        _check(db)
        if path.name == "devices.sqlite3":
            db.execute("""
                UPDATE grants SET state='revoked', content=NULL,
                    key_digest=lower(hex(randomblob(32)))
            """)
        elif path.name == _SNAPSHOT:
            db.execute("DELETE FROM sessions")
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_nodes'"
            ).fetchone():
                db.execute("DELETE FROM worker_leases")
                db.execute("DELETE FROM worker_results")
                db.execute("UPDATE worker_nodes SET state='disabled'")
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='server_jobs'"
            ).fetchone():
                # Snapshots taken before external workers have no checkpoint table.
                db.execute(WORKER_RESULTS_SCHEMA)
                db.row_factory = sqlite3.Row
                for row in db.execute("SELECT id,status FROM server_jobs").fetchall():
                    if row["status"] in _JOBS:
                        Journal._change(
                            db,
                            dict(row),
                            "review",
                            actor="restore",
                            error="已恢复备份，请核对原任务执行结果",
                        )
                        reviews += 1
                db.row_factory = None
        _check(db)
    return reviews


def restore(backup_dir: Path, data_dir: Path) -> int:
    source, target = local_path(backup_dir), local_path(data_dir)
    regular_file(source / _MANIFEST)
    manifest = json.loads((source / _MANIFEST).read_text(encoding="utf8"))
    files = _files(source)
    if files.get(_SNAPSHOT) != source / _SNAPSHOT or manifest != {
        "format": 1,
        "files": _digests(source),
    }:
        raise ValueError("invalid snapshot")
    _check_owners(files)
    _new_target(source, target)
    reviews = 0
    with _exclusive(target, restore=True):
        for key, file in files.items():
            copy = target / key
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, copy)
            if _hash(copy) != manifest["files"][key]:
                raise ValueError("copy verification failed")
            if _is_db(key):
                reviews += _sanitize(copy)
        # Only publish a startable registry after the entire restore succeeds.
        if os.path.lexists(target / _ACCOUNTS):
            raise FileExistsError
        (target / _SNAPSHOT).rename(target / _ACCOUNTS)
    return reviews


def _preview(path: Path) -> str:
    if path.suffix.lower() not in {".txt", ".md", ".csv"}:
        raise ValueError("unsupported file")
    version, digest, text = _snapshot(path)
    print("文件名", json.dumps(path.name, ensure_ascii=False))
    print("SHA-256", digest)
    print("内容预览（前 300 字）", json.dumps(text[:300], ensure_ascii=False))
    return version


async def _import_document(root: Path, path: Path, version: str) -> str:
    if postgres(root / _ACCOUNTS):
        raise ValueError("Use a versioned job upload in shared mode")
    users = IdentityStore(root / _ACCOUNTS)
    username = input("目标账号 ").strip()
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("目标账号密码 ")
    token, user = users.login(username, password)
    try:
        print("即将导入账号", user.username, "私有空间", user.workspace_id)
        if input("再次输入目标账号名称以确认 ") != user.username:
            raise ValueError("confirmation cancelled")
        if users.authenticate(token) != user:
            raise AuthenticationError
        if not re.fullmatch("[0-9a-f]{32}", user.workspace_id):
            raise ValueError("invalid workspace")
        space = local_path(root / "spaces" / user.workspace_id)
        db = local_path(space / "workspace.db")
        check_database(db)
        private_directory(space, exist_ok=True)
        store = SQLiteArtifactStore(db)
        await store.initialize()
        service = ArtifactService(
            store, path.parent, managed_dir=local_path(space / "artifacts")
        )
        item = await service.publish_file(
            path=path.name, expected_version=version, conversation_id="imported"
        )
        return item.id
    finally:
        users.logout(token)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TaskMind 离线维护")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("backup", "restore", "preview", "import"):
        cmd = commands.add_parser(action)
        if action != "preview":
            cmd.add_argument("--data-dir", required=True, type=Path)
        if action in ("backup", "restore"):
            cmd.add_argument("--backup-dir", required=True, type=Path)
        else:
            cmd.add_argument("--file", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "backup":
            backup(args.data_dir, args.backup_dir)
            print("备份校验通过。")
        elif args.action == "restore":
            count = restore(args.backup_dir, args.data_dir)
            print(f"恢复完成。需要核对的历史任务共 {count} 项。")
        else:
            path = local_path(args.file)
            version = _preview(path)
            if args.action == "import":
                root = local_path(args.data_dir)
                with _exclusive(root):
                    item = asyncio.run(_import_document(root, path, version))
                print("已导入私有产物", item)
        return 0
    except DatabaseInUseError:
        print("请先停止服务器。", file=sys.stderr)
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        AuthenticationError,
        getpass.GetPassWarning,
        EOFError,
        KeyboardInterrupt,
    ):
        print("操作未完成，请核对账号、目录、文件完整性与权限。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
