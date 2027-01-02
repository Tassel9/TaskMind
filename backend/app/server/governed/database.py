"""Explicit selection of embedded or shared storage for this server directory."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from .paths import check_database, regular_file


def postgres(path: Path) -> bool:
    return (path.parent / "cluster.json").exists()


def deployment(root: Path) -> str:
    file = root / "cluster.json"
    regular_file(file)
    name = json.loads(file.read_bytes())["schema"]
    if not re.fullmatch("tm_[a-f0-9]{32}", name):
        raise ValueError("Invalid cluster registry")
    return name


def connect(path: Path):
    check_database(path)
    device = path.name == "devices.sqlite3"
    root = path.parents[2] if device else path.parent
    if (root / "cluster.pending").exists():
        raise ValueError("Incomplete cluster cutover")
    if not postgres(root / "accounts.sqlite3"):
        connection = sqlite3.connect(path)
        if (
            not device
            and connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='cluster_cutover'"
            ).fetchone()
        ):
            connection.close()
            raise ValueError("Restore cluster.json before opening migrated data")
        return connection
    from .postgres import Connection

    return Connection(deployment(root), path.parent.name if device else None)


def attach_device(db, root: Path) -> bool:
    """Use the account transaction for both the grant and the job."""
    if not isinstance(db, sqlite3.Connection):
        return db.attach(root.name)
    path = root / "devices.sqlite3"
    check_database(path)
    if not path.is_file():
        return False
    db.execute("ATTACH DATABASE ? AS device", (str(path),))
    # Both databases use on-disk rollback journals. WAL cannot commit changes
    # across databases atomically after a crash.
    for pragma in ("PRAGMA main.journal_mode", "PRAGMA device.journal_mode"):
        if db.execute(pragma).fetchone()[0] not in ("delete", "persist", "truncate"):
            raise ValueError("device and job stores require rollback journals")
    return True
