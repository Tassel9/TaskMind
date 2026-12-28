"""Local, host-scoped fact ledger. Only immutable evidence is extracted by a model."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .facts import Fact, identity, validate_proposals
from .lifecycle import Lifecycle, pages

_SCHEMA = """
CREATE TABLE IF NOT EXISTS source (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS version (
    id INTEGER PRIMARY KEY, topic TEXT NOT NULL, field TEXT NOT NULL,
    payload TEXT NOT NULL, previous INTEGER REFERENCES version(id)
);
CREATE TABLE IF NOT EXISTS head (
    topic TEXT NOT NULL, field TEXT NOT NULL, version INTEGER REFERENCES version(id),
    PRIMARY KEY(topic,field)
);
CREATE TABLE IF NOT EXISTS support (
    version INTEGER REFERENCES version(id), source TEXT REFERENCES source(id),
    quote TEXT NOT NULL, PRIMARY KEY(version,source)
);
CREATE TABLE IF NOT EXISTS batch (
    id TEXT PRIMARY KEY, checksum TEXT NOT NULL, snapshot TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', result TEXT
);
CREATE TABLE IF NOT EXISTS dispute (
    topic TEXT NOT NULL, field TEXT NOT NULL,
    source TEXT NOT NULL REFERENCES source(id),
    payload TEXT NOT NULL, PRIMARY KEY(topic,field,source,payload)
);
CREATE TABLE IF NOT EXISTS requires (
    source TEXT REFERENCES source(id), prerequisite INTEGER REFERENCES version(id),
    PRIMARY KEY(source,prerequisite)
);
CREATE TABLE IF NOT EXISTS topic_work (
    topic TEXT PRIMARY KEY, epoch INTEGER NOT NULL, applied INTEGER DEFAULT 0,
    token INTEGER DEFAULT 0, leased_until REAL DEFAULT 0, page TEXT
);
CREATE INDEX IF NOT EXISTS support_source ON support(source);
CREATE INDEX IF NOT EXISTS dispute_source ON dispute(source);
CREATE TABLE IF NOT EXISTS resolution (
    id INTEGER PRIMARY KEY, topic TEXT, field TEXT, decision TEXT, actor TEXT
);
CREATE TABLE IF NOT EXISTS pending (
    source TEXT REFERENCES source(id), payload TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY(source,payload)
);
"""


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Record:
    version: int
    fact: Fact
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Ticket:
    batch: str
    path: Path
    items: tuple[tuple[str, str], ...]
    depends_on: tuple[int, ...]
    known: tuple[Fact, ...]


def _checksum(items, depends_on):
    return digest(json.dumps([items, depends_on]))


def _slot(f: Fact):
    """Only compare identical declarations with an explicit project and attribute."""
    project, sep, module = f.topic.partition("项目")
    if not project or not sep or f.quote.count(f.value) != 1:
        return None
    before, _, after = f.quote.partition(f.value)
    if project + sep not in before or (module and module not in before):
        return None
    return project, f.key, before, after


def _align(candidate, anchors):
    """A repeated literal declaration can disambiguate model topic drift."""
    slot = _slot(candidate)
    if slot is None:
        return candidate
    prior = anchors.setdefault(slot, candidate)
    if prior is None:
        return candidate
    # Reuse only the label. Keep the submitted value, category and source verbatim.
    return candidate.model_copy(update={"topic": prior.topic})


class FactLedger(Lifecycle):
    """A workspace has a separate database. All methods here are synchronous."""

    def __init__(self, root: Path, scope: str):
        if not scope.strip():
            raise ValueError("Missing trusted workspace scope")
        self.path = Path(root) / "facts" / (digest(scope) + ".sqlite")
        self.path.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def transaction(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def records(self) -> tuple[Record, ...]:
        with self.transaction() as db:
            return self._current(db)

    @classmethod
    def _current(cls, db):
        return cls._state(db)[0]

    @staticmethod
    def _state(db):
        required = {}
        for source, dep in db.execute("SELECT source,prerequisite FROM requires"):
            required.setdefault(source, set()).add(dep)
        challenges = list(
            db.execute("""
            SELECT topic,field,source FROM dispute d JOIN source s ON s.id=d.source
            WHERE NOT s.withdrawn
        """)
        )
        evidence = list(
            db.execute("""
            SELECT v.id,v.payload,s.source,s.quote,h.topic,h.field FROM head h
            JOIN version v ON v.id=h.version JOIN support s ON s.version=v.id
            JOIN source e ON s.source=e.id WHERE NOT e.withdrawn
            ORDER BY v.id DESC,s.source
        """)
        )
        # Start with each plausible challenge, then recompute if its prerequisites
        # disappear. On a negative cycle quarantine every involved key.
        blocked = frozenset((t, k) for t, k, _ in challenges)
        seen = set()
        while True:
            uncertain = blocked in seen
            if uncertain:
                blocked = frozenset().union(*seen)
            seen.add(blocked)
            live = set()
            while True:
                new = {
                    v
                    for v, _, s, _, t, k in evidence
                    if (t, k) not in blocked and not required.get(s, set()) - live
                }
                if new == live:
                    break
                live = new
            active = frozenset(
                (t, k) for t, k, s in challenges if not required.get(s, set()) - live
            )
            if active == blocked or uncertain:
                break
            blocked = active
        facts = {}
        refs = {}
        invalid = {sid for sid, deps in required.items() if deps - live}
        for vid, payload, src, quote, _, _ in evidence:
            if vid not in live or src in invalid:
                continue
            if vid not in facts:
                facts[vid] = Fact.model_validate_json(payload).model_copy(
                    update={"quote": quote}
                )
            refs.setdefault(vid, []).append(src)
        return (
            tuple(Record(v, f, tuple(refs[v])) for v, f in facts.items()),
            tuple(sorted(blocked)),
            invalid,
        )

    @staticmethod
    def _source(db, source: str, text: str) -> bool:
        if not source.strip() or not text.strip():
            raise ValueError("Missing source")
        old = db.execute(
            "SELECT digest,withdrawn FROM source WHERE id=?", (source,)
        ).fetchone()
        if old:
            if old != (digest(text), 0):
                raise ValueError("Source no longer current")
            return False
        db.execute("INSERT INTO source(id,digest) VALUES(?,?)", (source, digest(text)))
        return True

    @staticmethod
    def _publish(db, source: str, fact: Fact) -> int:
        key = identity(fact)
        old = db.execute(
            "SELECT v.id,v.payload FROM head h JOIN version v ON v.id=h.version "
            "WHERE h.topic=? AND h.field=?",
            key,
        ).fetchone()
        previous = Fact.model_validate_json(old[1]) if old else None
        if (
            previous
            and (previous.value, previous.kind) == (fact.value, fact.kind)
            and old[0] in {r.version for r in FactLedger._current(db)}
        ):
            vid = old[0]
        else:
            vid = db.execute(
                "INSERT INTO version(topic,field,payload,previous) VALUES(?,?,?,?)",
                (*key, fact.model_dump_json(), old[0] if old else None),
            ).lastrowid
            db.execute(
                "INSERT INTO head VALUES(?,?,?) ON CONFLICT(topic,field) "
                "DO UPDATE SET version=excluded.version",
                (*key, vid),
            )
        db.execute(
            "INSERT OR IGNORE INTO support VALUES(?,?,?)", (vid, source, fact.quote)
        )
        return vid

    @staticmethod
    def _hold(db, source, fact, reason):
        db.execute(
            "INSERT OR IGNORE INTO pending VALUES(?,?,?)",
            (source, fact.model_dump_json(), reason),
        )

    @classmethod
    def _blocked(cls, db):
        return cls._state(db)[1]

    def conflicts(self):
        with self.transaction() as db:
            return self._blocked(db)

    def view(self):
        with self.transaction() as db:
            return self._state(db)[:2]

    def begin(
        self,
        batch: str,
        sources: dict[str, str],
        *,
        depends_on: tuple[int, ...] = (),
        snapshot=None,
    ) -> Ticket | None:
        """The trusted host fixes source IDs and versions before dispatch."""
        if not batch.strip() or not 1 <= len(sources) <= 32:
            raise ValueError("Invalid batch")
        items = tuple(sorted(sources.items()))
        if any(
            not sid.strip() or not text.strip() or len(text) > 8000
            for sid, text in items
        ):
            raise ValueError("Invalid source")
        stamp = _checksum(items, depends_on)
        with self.transaction(write=True) as db:
            prior = db.execute(
                "SELECT checksum,status,snapshot FROM batch WHERE id=?", (batch,)
            ).fetchone()
            if prior and prior[0] != stamp:
                raise ValueError("Operation ID reused with different input")
            if prior and prior[1] != "open":
                return None
            known = self._current(db)
            if prior:
                snap = prior[2]
            else:
                if not set(depends_on).issubset(r.version for r in known):
                    raise ValueError("Unavailable dependency")
                snap = json.dumps(
                    snapshot
                    if snapshot is not None
                    else [(*identity(r.fact), r.version) for r in known]
                )
                db.execute(
                    "INSERT INTO batch(id,checksum,snapshot) VALUES(?,?,?)",
                    (batch, stamp, snap),
                )
            for sid, text in items:
                existing = db.execute(
                    "SELECT digest,withdrawn FROM source WHERE id=?", (sid,)
                ).fetchone()
                if existing and existing != (digest(text), 0):
                    raise ValueError("Source no longer current")
            return Ticket(
                batch, self.path, items, depends_on, tuple(r.fact for r in known)
            )

    def cancel(self, batch: str) -> bool:
        with self.transaction(write=True) as db:
            return bool(
                db.execute(
                    "UPDATE batch SET status='cancelled' WHERE id=? AND status='open'",
                    (batch,),
                ).rowcount
            )

    @staticmethod
    def _contest(db, source, fact):
        db.execute(
            "INSERT OR IGNORE INTO dispute VALUES(?,?,?,?)",
            (*identity(fact), source, fact.model_dump_json()),
        )

    def commit(
        self,
        ticket: Ticket,
        facts: dict[str, tuple[Fact, ...]],
        *,
        protected: frozenset[tuple[str, str]] = frozenset(),
    ) -> int:
        """A single atomic publication. No I/O to the model inside this lock."""
        if self.path != ticket.path or set(facts) != set(dict(ticket.items)):
            raise ValueError("Incomplete or foreign batch")
        for sid, text in ticket.items:
            validate_proposals(facts[sid], text)
        signature = digest(
            json.dumps(
                [
                    (sid, [x.model_dump_json() for x in facts[sid]])
                    for sid, _ in ticket.items
                ],
                sort_keys=True,
            )
        )
        with self.transaction(write=True) as db:
            row = db.execute(
                "SELECT checksum,status,snapshot,result FROM batch WHERE id=?",
                (ticket.batch,),
            ).fetchone()
            if not row or row[0] != _checksum(ticket.items, ticket.depends_on):
                raise ValueError("Invalid ticket")
            if row[1] == "cancelled":
                raise ValueError("Cancelled ticket")
            if row[1] == "done":
                if row[3] != signature:
                    raise ValueError("Operation ID reused with different proposals")
                return 0
            snapshot = {(t, k): v for t, k, v in json.loads(row[2])}
            current = {identity(r.fact): r for r in self._current(db)}
            blocked = set(self._blocked(db))
            if not set(ticket.depends_on).issubset(r.version for r in current.values()):
                raise ValueError("Stale dependency")
            before = pages(tuple(current.values()))
            anchors = {}
            existing = [r.fact for r in current.values()]
            for key in blocked:
                existing.extend(f for _, f in self._options(db, key))
            for label in existing:
                slot = _slot(label)
                if slot is not None:
                    prior = anchors.setdefault(slot, label)
                    if prior and identity(prior) != identity(label):
                        anchors[slot] = None
            groups = {}
            for sid, text in ticket.items:
                if not self._source(db, sid, text):
                    continue
                db.executemany(
                    "INSERT INTO requires VALUES(?,?)",
                    ((sid, v) for v in ticket.depends_on),
                )
                for f in facts[sid]:
                    if f.kind == "proposal":
                        self._hold(db, sid, f, "proposal")
                    else:
                        f = _align(f, anchors)
                        groups.setdefault(identity(f), []).append((sid, f))
            saved = 0
            for key, group in sorted(groups.items()):
                old = current.get(key)
                first = group[0][1]
                values = {(f.value, f.kind) for _, f in group}
                stale = snapshot.get(key) != (old.version if old else None)
                same = old and (old.fact.value, old.fact.kind) == (
                    first.value,
                    first.kind,
                )
                if stale and not old and key not in blocked:
                    # A withdrawal or loss of a required source must win.
                    raise ValueError("Prior fact no longer current")
                if (
                    key in blocked
                    or key in protected
                    or len(values) > 1
                    or (stale and not same)
                    or (old and old.fact.kind != first.kind)
                ):
                    for sid, f in group:
                        self._contest(db, sid, f)
                    continue
                for sid, f in group:
                    self._publish(db, sid, f)
                saved += 1
            if ticket.depends_on and not set(ticket.depends_on).issubset(
                r.version for r in self._current(db)
            ):
                raise ValueError("Would invalidate own dependencies")
            self._schedule(db, before)
            db.execute(
                "UPDATE batch SET status='done',result=? WHERE id=?",
                (signature, ticket.batch),
            )
            return saved

    def candidates(self, key: tuple[str, str]) -> tuple[tuple[str, Fact], ...]:
        with self.transaction() as db:
            return self._options(db, key)

    @staticmethod
    def _options(db, key):
        prior = tuple(
            (sid, Fact.model_validate_json(payload).model_copy(update={"quote": quote}))
            for sid, payload, quote in db.execute(
                "SELECT s.source,v.payload,s.quote FROM head h "
                "JOIN version v ON v.id=h.version "
                "JOIN support s ON s.version=v.id JOIN source a ON s.source=a.id "
                "WHERE h.topic=? AND h.field=? AND NOT a.withdrawn ORDER BY s.source",
                key,
            )
        )
        contested = tuple(
            (sid, Fact.model_validate_json(payload))
            for sid, payload in db.execute(
                "SELECT source,payload FROM dispute d JOIN source s ON s.id=d.source "
                "WHERE topic=? AND field=? AND NOT withdrawn ORDER BY source,payload",
                key,
            )
        )
        invalid = FactLedger._state(db)[2]
        contested = tuple(x for x in contested if x[0] not in invalid)
        return (
            tuple(x for x in prior if x[0] not in invalid) + contested
            if contested
            else ()
        )

    def resolve(
        self,
        key: tuple[str, str],
        *,
        expected: tuple[tuple[str, Fact], ...],
        chosen: tuple[str, Fact] | None,
        actor: str,
    ):
        """Trusted host decision with a read set. None dismisses the challengers."""
        with self.transaction(write=True) as db:
            if (
                not actor.strip()
                or not expected
                or self._options(db, key) != expected
                or (chosen is not None and chosen not in expected)
            ):
                raise ValueError("Stale or invalid review")
            before = pages(self._current(db))
            if chosen:
                db.execute("DELETE FROM dispute WHERE topic=? AND field=?", key)
                for sid, f in expected:
                    if (f.kind, f.value) == (chosen[1].kind, chosen[1].value):
                        self._publish(db, sid, f)
            db.execute("DELETE FROM dispute WHERE topic=? AND field=?", key)
            if chosen and not any(
                identity(r.fact) == key and chosen[0] in r.sources
                for r in self._current(db)
            ):
                raise ValueError("Invalidated decision")
            db.execute(
                "INSERT INTO resolution(topic,field,decision,actor) VALUES(?,?,?,?)",
                (*key, chosen[0] if chosen else None, actor),
            )
            self._schedule(db, before)
