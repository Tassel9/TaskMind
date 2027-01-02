"""PostgreSQL connections for one control plane and a pool of remote executors.

SQL values are always parameters. Only generated schema identifiers enter SQL.
Writers use a transaction-scoped deployment lock for multi-table invariants;
reads use MVCC. No model, worker, or client waits hold these transactions.
"""

from __future__ import annotations

import atexit
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

import psycopg
from psycopg_pool import ConnectionPool


def dsn():
    url = os.getenv("TASKMIND_DATABASE_URL")
    if not url:
        raise ValueError("Set TASKMIND_DATABASE_URL for this deployment")
    return url


@lru_cache(maxsize=4)
def _pool(url):
    pool = ConnectionPool(
        url,
        open=True,
        min_size=1,
        max_size=16,
        timeout=8,
        check=ConnectionPool.check_connection,
        kwargs={"connect_timeout": 6, "prepare_threshold": None},
    )
    atexit.register(pool.close)
    return pool


def _schema(name, space=None):
    if not re.fullmatch("tm_[0-9a-f]{32}", name):
        raise ValueError("Invalid deployment")
    if space is None:
        return name
    if not re.fullmatch("[0-9a-f]{32}", space):
        raise ValueError("Invalid device space")
    # PostgreSQL identifiers have a 63-byte limit. Use the full deployment
    # and workspace identity in a stable, collision-resistant namespace.
    import hashlib

    return "dev_" + hashlib.sha256((name + space).encode()).hexdigest()[:56]


_moving = ContextVar("taskmind_migration", default=None)


def _acquire(name):
    db = psycopg.connect(dsn(), autocommit=True, connect_timeout=6)
    try:
        if not db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,1))", (name,)
        ).fetchone()[0]:
            raise ValueError("Another control host is active")
        return db
    except BaseException:
        db.close()
        raise


class _Control:
    """A deployment generation outlives the TCP session holding its lock."""

    def __init__(self, db, generation, moving):
        self.db = db
        self.generation = generation
        self.moving = moving
        self.lock = threading.Lock()

    def recover(self, name, previous):
        # The caller already holds the deployment row FOR SHARE. A successor
        # cannot advance the generation until this transaction has ended.
        with self.lock:
            if _controls.get(name) is not self:
                raise psycopg.OperationalError("Control host stopped")
            if self.db is not previous:
                return  # Another transaction has just restored this generation.
            if self.moving:
                raise psycopg.OperationalError("Migration lock lost")
            self.db.close()
            try:
                self.db = _acquire(name)
            except ValueError:
                raise psycopg.OperationalError("Control lock lost") from None


_controls: dict[str, _Control] = {}


@contextmanager
def leader(name, *, moving=False):
    db = _acquire(_schema(name))
    try:
        if name in _controls:
            raise ValueError("Another control host is active")
        if (
            moving
            and not db.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s,3))", (name,)
            ).fetchone()[0]
        ):
            raise ValueError("Stop maintenance writers before cutover")
        row = db.execute(
            "UPDATE " + name + ".deployment SET generation=generation+1 "
            "WHERE id=1 AND active RETURNING generation"
        ).fetchone()
        if not row:
            raise ValueError("Inactive cluster")
        control = _controls[name] = _Control(db, row[0], moving)
        previous = _moving.set(name if moving else None)
        try:
            yield db
        finally:
            _moving.reset(previous)
            with control.lock:
                _controls.pop(name)
                control.db.close()
    finally:
        db.close()


class Row(dict):
    def __getitem__(self, key):
        return (
            tuple(self.values())[key]
            if isinstance(key, int)
            else super().__getitem__(key)
        )


def _row(cursor):
    names = [field.name for field in cursor.description or ()]
    return lambda values: Row(zip(names, values, strict=True))


class Connection:
    def __init__(self, name, space=None):
        self.name = _schema(name)
        self.schema = _schema(name, space)
        self.device_schema = None
        self.pool = _pool(dsn())
        self.raw = self.pool.getconn()
        try:
            self.raw.row_factory = _row
            self.raw.execute("SET LOCAL statement_timeout='15s'")
            if (
                _moving.get() != name
                and not self.raw.execute(
                    "SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,3))",
                    (name,),
                ).fetchone()[0]
            ):
                if name in _controls:
                    raise psycopg.OperationalError("Deployment is migrating")
                raise ValueError("Deployment is migrating")
            control = _controls.get(name)
            previous = control.db if control else None
            # The idle socket can still look open after a TCP session is lost.
            # Verify the advisory lock from the current transaction instead.
            pid = (
                previous.info.backend_pid if previous and not previous.closed else None
            )
            row = self.raw.execute(
                "SELECT active,generation,EXISTS(SELECT FROM pg_locks "
                "WHERE locktype='advisory' AND pid=%s AND granted AND objsubid=1 "
                "AND mode='ExclusiveLock' "
                "AND classid::bigint=((hashtextextended(%s,1)>>32)&4294967295) "
                "AND objid::bigint=(hashtextextended(%s,1)&4294967295)) AS held "
                "FROM " + self.name + ".deployment WHERE id=1 FOR SHARE",
                (pid, name, name),
            ).fetchone()
            if control:
                if not row or not row[0] or control.generation != row[1]:
                    raise psycopg.OperationalError("Control host was replaced")
                if not row[2]:
                    control.recover(name, previous)
            elif not row or not row[0]:
                raise ValueError("Deployment is not active")
            if space:
                self.raw.execute("CREATE SCHEMA IF NOT EXISTS " + self.schema)
            self.raw.execute("SET LOCAL search_path TO " + self.schema)
        except BaseException:
            self.close()
            raise

    def attach(self, space):
        self.device_schema = _schema(self.name, space)
        return self.raw.execute(
            "SELECT to_regclass(%s) IS NOT NULL", (self.device_schema + ".grants",)
        ).fetchone()[0]

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        if kind is None:
            self.raw.commit()
        else:
            self.raw.rollback()

    def close(self):
        if self.raw is not None:
            raw, self.raw = self.raw, None
            try:
                raw.rollback()
            finally:
                self.pool.putconn(raw)

    def executescript(self, sql):
        for statement in sql.split(";"):
            if statement.strip():
                self.execute(statement)

    def execute(self, sql, params=()):
        q = sql.strip()
        if q in {"PRAGMA foreign_keys=ON", "BEGIN"}:
            return None
        if q == "BEGIN IMMEDIATE":
            return self.raw.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,2))", (self.name,)
            )
        if q in {"PRAGMA table_info(grants)", "PRAGMA device.table_info(grants)"}:
            return self.raw.execute(
                "SELECT column_name AS name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name='grants'",
                (self.device_schema if "device." in q else self.schema,),
            )
        if self.device_schema:
            q = q.replace("device.grants", self.device_schema + ".grants")
        if q.startswith("CREATE TABLE"):
            q = re.sub(r"\bINTEGER\b", "BIGINT", q)
            q = re.sub(r"\bREAL\b", "DOUBLE PRECISION", q)
            q = re.sub(r"\bBLOB\b", "BYTEA", q)
            q = q.replace("seq BIGINT PRIMARY KEY", "seq BIGSERIAL PRIMARY KEY")
            q = re.sub(
                r"(CREATE TABLE IF NOT EXISTS (?:server_jobs|agent_revisions)\s*\()",
                r"\1 rowid BIGSERIAL,",
                q,
            )
        q = q.replace("?", "%s")
        try:
            return self.raw.execute(q, params)
        except psycopg.IntegrityError:
            raise sqlite3.IntegrityError("Constraint violation") from None
