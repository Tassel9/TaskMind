"""Offline, verified handover of the scheduling authority and immutable files."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app.artifact import ArtifactService, SQLiteArtifactStore

from .app import create_server
from .database import connect, deployment, postgres
from .devices import _transaction
from .maintenance import _check, _check_owners, _exclusive, _files
from .objects import Objects, initialize
from .paths import local_path, private_directory, regular_file
from .releases import Releases

# Only product tables, in dependency order. Never execute imported DDL.
TABLES = (
    "users",
    "team_organizations",
    "teams",
    "team_members",
    "team_services",
    "team_ledger",
    "team_events",
    "writer_memory",
    "agent_revisions",
    "server_jobs",
    "job_requests",
    "job_events",
    "worker_nodes",
    "worker_results",
    "worker_history",
)


async def _schema(root):
    app = create_server(root)
    jobs = app.state.jobs
    await Releases(jobs.db.path, jobs.agent).load()
    if postgres(jobs.db.path):
        with closing(connect(jobs.db.path)) as db, db:
            initialize(db)


def _copy_registry(src, dest, *, to_pg):
    sqlite = src if to_pg else dest
    with (
        closing(sqlite3.connect(sqlite)) as local,
        closing(connect(dest if to_pg else src)) as pg,
        local,
        pg,
    ):
        _check(local)
        reader, writer = (local, pg) if to_pg else (pg, local)
        counts = {}
        for table in TABLES if src.name == "accounts.sqlite3" else ("grants",):
            fields = [r[1] for r in local.execute(f"PRAGMA table_info({table})")]
            if not fields:
                continue
            if not all(re.fullmatch("[a-z_][a-z_0-9]*", key) for key in fields):
                raise ValueError("Unexpected column")
            names = ",".join(fields)
            marks = ",".join("?" for _ in fields)
            total = 0
            order = (
                " ORDER BY rowid" if table in ("agent_revisions", "server_jobs") else ""
            )
            for row in reader.execute(f"SELECT {names} FROM {table}" + order):
                values = tuple(row) if to_pg else tuple(row.values())
                writer.execute(f"INSERT INTO {table}({names}) VALUES({marks})", values)
                total += 1
            if writer.execute(f"SELECT count(*) FROM {table}").fetchone()[0] != total:
                raise ValueError("Count mismatch")
            counts[table] = total
            if to_pg and "seq" in fields and total:
                pg.execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}','seq'),max(seq)) "
                    f"FROM {table}"
                )
        if src.name == "accounts.sqlite3":
            # A copied login or unattended service token must never work on two hosts.
            writer.execute(
                "UPDATE users SET disabled=1 WHERE user_id IN "
                "(SELECT user_id FROM team_services)"
            )
            writer.execute("UPDATE worker_nodes SET state='disabled'")
            from .journal import Journal

            for row in writer.execute(
                "SELECT id,status FROM server_jobs WHERE status='running'"
            ).fetchall():
                Journal._change(
                    writer,
                    {"id": row[0], "status": row[1]},
                    "review",
                    actor="cutover",
                    error="迁移前的执行结果待核实",
                )
        else:
            writer.execute(
                "UPDATE grants SET state='revoked',content=NULL,key_digest=NULL"
            )
        _check(local)
        return counts


async def _move_files(source, target, space, to_pg):
    local, shared = (source, target) if to_pg else (target, source)
    root = local / "spaces" / space
    store = SQLiteArtifactStore(root / "workspace.db")
    objects = Objects(shared / "accounts.sqlite3", space)
    if not to_pg:
        private_directory(root, exist_ok=True)
        await store.initialize()
    if to_pg and not (root / "workspace.db").exists():
        return 0
    service = ArtifactService(store, root / "files", managed_dir=root / "artifacts")
    first, second = (store, objects) if to_pg else (objects, store)
    items = await first.list(limit=2**31 - 1)
    for item in items:
        if not item.filename or not re.fullmatch("[0-9a-f]{32}", item.id):
            raise ValueError("Unsupported artifact")
        if Path(item.filename).name != item.filename or ":" in item.filename:
            raise ValueError("Invalid filename")
        if to_pg:
            data = service.read_managed(item, max_content_bytes=item.size_bytes).content
            objects.save(item, data)
        else:
            data = objects.read_managed(item, max_content_bytes=item.size_bytes).content
            folder = root / "artifacts" / item.id
            folder.mkdir(parents=True)
            with (folder / item.filename).open("xb") as f:
                f.write(data)
            existing = await store.get(item.id)
            if not existing:
                await store.create(item)
            elif existing.sha256 != item.sha256:
                raise ValueError("Artifact receipt conflict")
        check = await second.get(item.id)
        (objects if to_pg else service).read_managed(check)
    return len(items)


def _legacy(source, target, to_pg):
    # The local task planner stays dormant while job.* owns execution.
    # Preserve its database and files for a lossless return to personal mode.
    if to_pg:
        with closing(connect(target / "accounts.sqlite3")) as db, db:
            db.execute(
                "CREATE TABLE legacy_private(path TEXT PRIMARY KEY, "
                "checksum TEXT NOT NULL, body BYTEA NOT NULL)"
            )
            for key, file in _files(source).items():
                parts = Path(key).parts
                if len(parts) < 3 or parts[2] not in ("workspace.db", "tasks", "files"):
                    continue
                if parts[2] == "workspace.db":
                    with (
                        closing(sqlite3.connect(file)) as old,
                        closing(sqlite3.connect(":memory:")) as copy,
                    ):
                        old.backup(copy)
                        _check(copy)
                        data = copy.serialize()
                else:
                    data = file.read_bytes()
                db.execute(
                    "INSERT INTO legacy_private VALUES(?,?,?)",
                    (key, hashlib.sha256(data).hexdigest(), data),
                )
    else:
        with closing(connect(source / "accounts.sqlite3")) as db, db:
            for row in db.execute("SELECT * FROM legacy_private"):
                file = local_path(target / row["path"])
                if (
                    not file.is_relative_to(target / "spaces")
                    or hashlib.sha256(row["body"]).hexdigest() != row["checksum"]
                ):
                    raise ValueError("Invalid legacy copy")
                file.parent.mkdir(parents=True, exist_ok=True)
                with file.open("xb") as stream:
                    stream.write(row["body"])


async def _copy(source, target, to_pg):
    dest = target / "accounts.sqlite3" if to_pg else target / "registry.staged"
    if to_pg:
        await _schema(target)
    else:
        with tempfile.TemporaryDirectory(dir=target) as stage:
            await _schema(Path(stage))
            (Path(stage) / "accounts.sqlite3").rename(dest)
    _legacy(source, target, to_pg)
    src = source / "accounts.sqlite3"
    with closing(sqlite3.connect(src) if to_pg else connect(src)) as db, db:
        spaces = [r[0] for r in db.execute("SELECT workspace_id FROM users")]
        if (
            not to_pg
            or db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='teams'"
            ).fetchone()
        ):
            spaces.extend(r[0] for r in db.execute("SELECT workspace_id FROM teams"))
    counts = _copy_registry(src, dest, to_pg=to_pg)
    counts.update(artifacts=0, grants=0)
    for space in spaces:
        if not re.fullmatch("[0-9a-f]{32}", space):
            raise ValueError("Invalid workspace")
        counts["artifacts"] += await _move_files(source, target, space, to_pg)
        old, new = [root / "spaces" / space for root in (source, target)]
        if to_pg and not (old / "devices.sqlite3").exists():
            continue
        if not to_pg:
            with closing(connect(src)) as db, db:
                if not db.attach(space):
                    continue
        with _transaction(new):
            pass
        counts["grants"] += _copy_registry(
            old / "devices.sqlite3", new / "devices.sqlite3", to_pg=to_pg
        )["grants"]
    return counts


async def promote(root):
    import psycopg

    from .postgres import dsn

    root = local_path(root)
    if postgres(root / "accounts.sqlite3"):
        raise ValueError("Already shared")
    with _exclusive(root), tempfile.TemporaryDirectory() as tmp:
        _check_owners(_files(root))
        name = "tm_" + uuid4().hex
        with psycopg.connect(dsn(), connect_timeout=6) as db:
            db.execute("CREATE SCHEMA " + name)
            db.execute(
                "CREATE TABLE "
                + name
                + ".deployment(id int PRIMARY KEY,active boolean,"
                "generation bigint DEFAULT 0)"
            )
            db.execute("INSERT INTO " + name + ".deployment(id,active) VALUES(1,true)")
        temp = Path(tmp).resolve()
        binding = json.dumps({"schema": name})
        (temp / "cluster.json").write_text(binding, encoding="utf8")
        pending = root / "cluster.pending"
        with pending.open("x", encoding="utf8") as f:
            f.write(binding)
            f.flush()
            os.fsync(f.fileno())
        try:
            # A reserved SQLite transaction blocks any pre-existing CLI writer.
            with closing(sqlite3.connect(root / "accounts.sqlite3")) as guard, guard:
                guard.execute("BEGIN IMMEDIATE")
                counts = await _copy(root, temp, True)
                # Also fence older single-node binaries, which do not know
                # about cluster.json. The pre-upgrade backup remains independent.
                guard.execute(
                    "CREATE TABLE cluster_cutover(schema_name TEXT PRIMARY KEY)"
                )
                guard.execute("INSERT INTO cluster_cutover VALUES(?)", (name,))
                guard.execute("DELETE FROM sessions")
                for table in ("users", "sessions", "server_jobs", "agent_revisions"):
                    if guard.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone():
                        for op in ("INSERT", "UPDATE", "DELETE"):
                            guard.execute(
                                f"CREATE TRIGGER frozen_{table}_{op} "
                                f"BEFORE {op} ON {table} "
                                "BEGIN SELECT RAISE(ABORT,'Migrated server'); END"
                            )
        except Exception:
            if pending.is_file() and pending.read_text(encoding="utf8") == binding:
                pending.unlink()
            raise
        pending.replace(root / "cluster.json")
        return counts


async def demote(root, target):
    from .postgres import leader

    root, target = local_path(root), local_path(target)
    if target.is_relative_to(root):
        raise ValueError("Independent directory required")
    name = deployment(root)
    private_directory(target)
    with (
        _exclusive(root),
        leader(name, moving=True) as control,
        _exclusive(target, restore=True),
    ):
        counts = await _copy(root, target, False)
        # No startable target exists until the former writer is fenced.
        accounts = target / "accounts.sqlite3"
        pending = target / "registry.staged"
        regular_file(pending)
        if os.path.lexists(accounts):
            raise FileExistsError
        control.execute("UPDATE " + name + ".deployment SET active=false WHERE id=1")
        pending.rename(accounts)
        return counts


def main():
    parser = argparse.ArgumentParser(description="Offline TaskMind cluster migration")
    parser.add_argument("--data-dir", type=Path, required=True)
    cli = parser.add_subparsers(dest="action", required=True)
    cli.add_parser("promote")
    cli.add_parser("demote").add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = asyncio.run(
            promote(args.data_dir)
            if args.action == "promote"
            else demote(args.data_dir, args.target)
        )
        print(json.dumps(result))
    except Exception:
        print(
            "Cutover not confirmed. Keep both hosts offline and verify the registry.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
