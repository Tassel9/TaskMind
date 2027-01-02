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


_generations: dict[str, int] = {}
_moving = ContextVar("taskmind_migration", default=None)


@contextmanager
def leader(name, *, moving=False):
    with psycopg.connect(dsn(), autocommit=True, connect_timeout=6) as db:
        if not db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,1))", (_schema(name),)
        ).fetchone()[0]:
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
        _generations[name] = row[0]
        previous = _moving.set(name if moving else None)
        try:
            yield db
        finally:
            _moving.reset(previous)
            if _generations.get(name) == row[0]:
                _generations.pop(name)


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
                raise ValueError("Deployment is migrating")
            row = self.raw.execute(
                "SELECT active,generation FROM "
                + self.name
                + ".deployment WHERE id=1 FOR SHARE"
            ).fetchone()
            if not row or not row[0] or _generations.get(name, row[1]) != row[1]:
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
