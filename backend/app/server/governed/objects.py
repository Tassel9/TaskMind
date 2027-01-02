"""Immutable content-addressed files behind workspace-scoped receipts."""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import closing

from app.artifact.models import Artifact, ArtifactKind
from app.artifact.service import FileSnapshot

from .database import connect


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS object_versions(
            checksum TEXT PRIMARY KEY, content BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS object_receipts(
            workspace_id TEXT NOT NULL, id TEXT NOT NULL, operation_id TEXT,
            checksum TEXT NOT NULL REFERENCES object_versions(checksum),
            run_id TEXT, conversation_id TEXT,
            created_at REAL NOT NULL, metadata TEXT NOT NULL,
            PRIMARY KEY(workspace_id,id), UNIQUE(workspace_id,operation_id)
        );
        CREATE INDEX IF NOT EXISTS by_space
            ON object_receipts(workspace_id,created_at DESC);
    """)


class Objects:
    def __init__(self, path, space):
        self.path = path
        self.space = space
        self.store = self

    def save(self, item, content):
        checksum = hashlib.sha256(content).hexdigest()
        if item.sha256 != checksum or item.size_bytes != len(content):
            raise ValueError("Artifact digest mismatch")
        with closing(connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO object_versions VALUES(?,?) ON CONFLICT DO NOTHING",
                (checksum, content),
            )
            db.execute(
                "INSERT INTO object_receipts VALUES(?,?,?,?,?,?,?,?)",
                (
                    self.space,
                    item.id,
                    item.operation_id,
                    checksum,
                    item.run_id,
                    item.conversation_id,
                    item.created_at.timestamp(),
                    item.model_dump_json(),
                ),
            )
        return item

    async def publish(self, job, content):
        item = Artifact(
            kind=ArtifactKind.FILE,
            title=job["title"],
            filename=job["id"] + ".txt",
            mime_type="text/plain",
            size_bytes=len(content),
            sha256=job["draft_digest"],
            run_id=job["id"],
            conversation_id=job["id"],
            task_id=job["id"],
            operation_id="job-" + job["id"],
        )
        return await asyncio.to_thread(self.save, item, content)

    def _find(self, filters, limit):
        args = [self.space]
        sql = "SELECT metadata FROM object_receipts WHERE workspace_id=?"
        for name, value in filters.items():
            if value is not None:
                sql += f" AND {name}=?"
                args.append(value)
        with closing(connect(self.path)) as db, db:
            rows = db.execute(sql + " ORDER BY created_at DESC LIMIT ?", (*args, limit))
            return tuple(Artifact.model_validate_json(row[0]) for row in rows)

    async def get(self, artifact_id):
        items = await asyncio.to_thread(self._find, {"id": artifact_id}, 1)
        return items[0] if items else None

    async def get_by_operation(self, operation_id):
        items = await asyncio.to_thread(self._find, {"operation_id": operation_id}, 1)
        return items[0] if items else None

    async def list(self, *, run_id=None, conversation_id=None, limit=50):
        return await asyncio.to_thread(
            self._find, {"run_id": run_id, "conversation_id": conversation_id}, limit
        )

    def read_managed(self, artifact, *, max_content_bytes=0, destination=None):
        with closing(connect(self.path)) as db, db:
            row = db.execute(
                "SELECT content FROM object_versions "
                "JOIN object_receipts USING(checksum)"
                " WHERE workspace_id=? AND id=? AND checksum=?",
                (self.space, artifact.id, artifact.sha256),
            ).fetchone()
        if (
            not row
            or hashlib.sha256(row[0]).hexdigest() != artifact.sha256
            or len(row[0]) != artifact.size_bytes
        ):
            raise ValueError("Missing or invalid object version")
        if destination is not None:
            destination.write(row[0])
        return FileSnapshot(
            artifact.filename,
            artifact.sha256,
            artifact.sha256,
            len(row[0]),
            row[0] if len(row[0]) <= max_content_bytes else None,
        )
