"""Restartable topic materialization. Facts stay authoritative on cache misses."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from .facts import identity


@dataclass(frozen=True)
class TopicJob:
    topic: str
    epoch: int
    token: int
    page: str


def pages(records):
    groups = {}
    for r in records:
        topic, field = identity(r.fact)
        groups.setdefault(topic, []).append(
            [r.version, field, r.fact.value, r.fact.kind]
        )
    return {
        topic: json.dumps(rows, ensure_ascii=False) for topic, rows in groups.items()
    }


class Lifecycle:
    def _schedule(self, db, before):
        after = pages(self._current(db))
        for topic in before.keys() | after.keys():
            if before.get(topic) != after.get(topic):
                db.execute(
                    "INSERT INTO topic_work(topic,epoch) VALUES(?,1) ON CONFLICT(topic)"
                    " DO UPDATE SET epoch=epoch+1,leased_until=0,page=NULL",
                    (topic,),
                )

    def claim(self, *, seconds: float = 30) -> TopicJob | None:
        with self.transaction(write=True) as db:
            now = time.time()
            row = db.execute(
                "UPDATE topic_work SET leased_until=?,token=token+1 WHERE topic=("
                "SELECT topic FROM topic_work WHERE applied<epoch AND leased_until<=? "
                "ORDER BY topic LIMIT 1) RETURNING topic,epoch,token",
                (now + seconds, now),
            ).fetchone()
            if row:
                return TopicJob(*row, pages(self._current(db)).get(row[0], "[]"))
            return None

    def finish(self, job: TopicJob) -> bool:
        with self.transaction(write=True) as db:
            return bool(
                db.execute(
                    "UPDATE topic_work SET applied=epoch,page=?,leased_until=0 "
                    "WHERE topic=? AND epoch=? AND token=? "
                    "AND leased_until>? AND applied<epoch",
                    (job.page, job.topic, job.epoch, job.token, time.time()),
                ).rowcount
            )

    def drain(self, limit: int = 32):
        for _ in range(limit):
            job = self.claim()
            if job is None:
                break
            self.finish(job)

    def grouped(self):
        """Use only projections for the current revision with a live fallback."""
        with self.transaction() as db:
            ready = dict(
                db.execute(
                    "SELECT topic,page FROM topic_work "
                    "WHERE epoch=applied AND page IS NOT NULL"
                )
            )
            if db.execute(
                "SELECT 1 FROM topic_work WHERE epoch>applied LIMIT 1"
            ).fetchone():
                ready.update(pages(self._current(db)))
            return {t: json.loads(s) for t, s in sorted(ready.items()) if s != "[]"}

    def withdraw(self, sid: str) -> bool:
        """Durable tombstone, including when the extractor has not yet returned."""
        if not sid.strip():
            raise ValueError("Missing source")
        with self.transaction(write=True) as db:
            before = pages(self._current(db))
            changed = db.execute(
                "INSERT INTO source(id,digest,withdrawn) VALUES(?,'',1) "
                "ON CONFLICT(id) DO UPDATE SET withdrawn=1 WHERE NOT withdrawn",
                (sid,),
            ).rowcount
            self._schedule(db, before)
            return bool(changed)
