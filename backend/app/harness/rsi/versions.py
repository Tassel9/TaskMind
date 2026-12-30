"""Local policy history. No strategy is executed or enabled by this module."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .review import Manifest, Trial, evaluate


def _json(value: object) -> str:
    # JSON would silently collapse keys such as 1 and "1" into the same key.
    def check_keys(item: object) -> None:
        if isinstance(item, dict):
            for key, val in item.items():
                if not isinstance(key, str):
                    raise ValueError("JSON keys must be strings")
                check_keys(val)
        elif isinstance(item, (tuple, list)):
            for val in item:
                check_keys(val)

    check_keys(value)
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def fingerprint(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


@dataclass(frozen=True)
class Head:
    version_id: str
    revision: int
    branch: str = "experiment"


@dataclass(frozen=True)
class Version:
    version_id: str
    parent: str | None
    policy: dict
    metadata: dict


_SCHEMA = """
CREATE TABLE IF NOT EXISTS rsi_versions(
    id TEXT PRIMARY KEY, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rsi_heads(
    branch TEXT PRIMARY KEY, version TEXT NOT NULL REFERENCES rsi_versions(id),
    revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rsi_history(
    seq INTEGER PRIMARY KEY, occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    action TEXT NOT NULL, branch TEXT NOT NULL,
    version TEXT NOT NULL REFERENCES rsi_versions(id), details TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS rsi_once ON rsi_history(version, action)
    WHERE action IN ('review','finalize');
"""


def _log(db, action: str, branch: str, version_id: str, **details) -> None:
    db.execute(
        "INSERT INTO rsi_history(action,branch,version,details) VALUES(?,?,?,?)",
        (action, branch, version_id, _json(details)),
    )


def _get(db, version_id: str) -> Version:
    row = db.execute(
        "SELECT body FROM rsi_versions WHERE id=?", (version_id,)
    ).fetchone()
    if not row:
        raise ValueError("unknown version")
    body = json.loads(row[0])
    if fingerprint(body) != version_id:
        raise ValueError("version content drift")
    return Version(version_id=version_id, **body)


def _head(db, branch: str) -> Head:
    row = db.execute(
        "SELECT version,revision FROM rsi_heads WHERE branch=?", (branch,)
    ).fetchone()
    if not row:
        raise ValueError("unknown branch")
    return Head(*row, branch)


def _check(db, branch: str, head: Head) -> None:
    # Called inside BEGIN IMMEDIATE. The revision also rejects A -> B -> A races.
    if _head(db, branch) != head:
        raise ValueError("stale or mismatched branch head")


def _advance(db, head: Head, version_id: str) -> Head:
    changed = db.execute(
        "UPDATE rsi_heads SET version=?, revision=revision+1 "
        "WHERE branch=? AND version=? AND revision=?",
        (version_id, head.branch, head.version_id, head.revision),
    )
    if changed.rowcount != 1:
        raise ValueError("stale branch head")
    return Head(version_id, head.revision + 1, head.branch)


def _save(db, parent: str | None, policy: dict, metadata: dict) -> str:
    if not isinstance(policy, dict) or not isinstance(metadata, dict):
        raise ValueError("policy and metadata must be JSON objects")
    body = {"parent": parent, "policy": policy, "metadata": metadata}
    version_id = fingerprint(body)
    saved = db.execute(
        "INSERT OR IGNORE INTO rsi_versions VALUES(?,?)", (version_id, _json(body))
    )
    if saved.rowcount:
        _log(db, "register", "", version_id, parent=parent)
    _get(db, version_id)
    return version_id


def _decision(db, version_id: str, action: str) -> dict:
    row = db.execute(
        "SELECT branch,details FROM rsi_history WHERE version=? AND action=?",
        (version_id, action),
    ).fetchone()
    return dict(branch=row[0], **json.loads(row[1])) if row else {}


def _identities(expected: Manifest, trials: Sequence[Trial]) -> set[str]:
    # Persist opaque identifiers only. Final review must use fresh cases and runs.
    return (
        {fingerprint(["case", name]) for name in expected}
        | {fingerprint(["spec", spec]) for _, spec, _ in expected.values()}
        | {fingerprint(["run", r.run_id]) for r in trials if r.run_id is not None}
    )


def _split_history(db, candidate: str, expected: Manifest, issues: set[str]) -> dict:
    """A shared final set is available only to versions frozen before unsealing."""
    selected, holdout = (
        _identities({k: v for k, v in expected.items() if v[0] == split}, ())
        for split in ("selection", "holdout")
    )
    registered = db.execute(
        "SELECT seq FROM rsi_history WHERE action='register' AND version=?",
        (candidate,),
    ).fetchone()[0]
    for seq, details in db.execute(
        "SELECT seq,details FROM rsi_history WHERE action IN ('review','finalize')"
    ):
        previous = json.loads(details)
        sealed = previous.get("holdout_ids", ())
        if selected.intersection(sealed) or holdout.intersection(
            previous.get("selection_ids", ())
        ):
            issues.add("split_contamination")
        if seq < registered and holdout.intersection(sealed):
            issues.add("holdout_already_opened")
    return dict(selection_ids=sorted(selected), holdout_ids=sorted(holdout))


class VersionStore:
    """Immutable version documents, mutable branch heads and append-only decisions."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)
            for table in ("rsi_versions", "rsi_history"):
                for op in ("UPDATE", "DELETE"):
                    db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {table}_{op} BEFORE {op} "
                        f"ON {table} BEGIN SELECT RAISE(ABORT,'immutable'); END"
                    )

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self, policy: dict, metadata: dict) -> str:
        """Both pointers start at the explicitly supplied host baseline."""
        with self._db(write=True) as db:
            root = _save(db, None, policy, metadata)
            if db.execute("SELECT 1 FROM rsi_heads").fetchone():
                if not _decision(db, root, "initialize"):
                    raise ValueError("root version drift")
                return root
            db.executemany(
                "INSERT INTO rsi_heads VALUES(?,?,0)",
                [(name, root) for name in ("experiment", "approved")],
            )
            _log(db, "initialize", "experiment", root, revision=0)
            return root

    def get(self, version_id: str) -> Version:
        with self._db() as db:
            return _get(db, version_id)

    def head(self, branch: str = "experiment") -> Head:
        with self._db() as db:
            return _head(db, branch)

    def fork(self, branch: str, *, head: Head) -> Head:
        """Create an experiment branch. Never overwrite either built-in pointer."""
        if not branch.strip() or branch != branch.strip():
            raise ValueError("invalid branch name")
        with self._db(write=True) as db:
            _check(db, head.branch, head)
            created = db.execute(
                "INSERT OR IGNORE INTO rsi_heads VALUES(?,?,0)",
                (branch, head.version_id),
            )
            if not created.rowcount:
                raise ValueError("branch exists")
            _log(db, "fork", branch, head.version_id, source=head.branch, revision=0)
            return _head(db, branch)

    def register(self, policy: dict, metadata: dict, *, parent: str) -> str:
        """Bind the model and trial manifest before evaluating a new candidate."""
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be a JSON object")
        for key in ("model", "manifest_hash"):
            if not isinstance(metadata.get(key), str) or not metadata[key].strip():
                raise ValueError(f"missing {key}")
        with self._db(write=True) as db:
            _get(db, parent)
            return _save(db, parent, policy, metadata)

    def review(
        self,
        trials: Sequence[Trial],
        *,
        candidate: str,
        expected: Manifest,
        model: str,
        head: Head,
        branch: str = "experiment",
    ) -> dict:
        """Select once. Only the named experimental pointer can advance."""
        if branch == "approved":
            raise ValueError("approval requires manual review")
        with self._db(write=True) as db:
            _check(db, branch, head)
            version = _get(db, candidate)
            if version.parent != head.version_id:
                raise ValueError("candidate parent mismatch")
            report = self._review(
                db, version, trials, expected, model, branch, "review"
            )
            if report["eligible"]:
                _advance(db, head, candidate)
            return report

    def finalize(
        self,
        trials: Sequence[Trial],
        *,
        candidate: str,
        expected: Manifest,
        model: str,
    ) -> dict:
        """Once-only sealed evaluation, using the same parent as selection."""
        with self._db(write=True) as db:
            version = _get(db, candidate)
            prior = _decision(db, candidate, "review")
            if not prior.get("eligible") or prior["sealed"]:
                raise ValueError("no pending final review")
            return self._review(
                db, version, trials, expected, model, prior["branch"], "finalize"
            )

    @staticmethod
    def _review(db, version, trials, expected, model, branch, action) -> dict:
        candidate = version.version_id
        if _decision(db, candidate, action):
            raise ValueError("already reviewed")
        _get(db, version.parent)
        report = evaluate(
            trials,
            candidate=candidate,
            expected=expected,
            model=model,
            parent=version.parent,
        )
        issues = set(report["reasons"])
        metadata = version.metadata
        manifest_key = "manifest_hash" if action == "review" else "final_manifest_hash"
        if metadata.get(manifest_key) != fingerprint(expected):
            issues.add("manifest_drift")
        if metadata["model"] != model:
            issues.add("model_drift")
        identities: set[str] = set()
        split_ids = {}
        sealed = False
        if "invalid_manifest" not in issues:
            splits = {slot[0] for slot in expected.values()}
            split_ids = _split_history(db, candidate, expected, issues)
            identities = _identities(
                expected, () if "invalid_trial" in issues else trials
            )
            sealed = "holdout" in splits
            if action == "review":
                if "selection" not in splits:
                    issues.add("missing_selection")
            else:
                prior = _decision(db, candidate, "review")
                if splits != {"holdout", "boundary"}:
                    issues.add("invalid_final_split")
                if identities.intersection(prior["identities"]):
                    issues.add("reused_selection_data")
        report.update(eligible=not issues, reasons=sorted(issues))
        _log(
            db,
            action,
            branch,
            candidate,
            parent=version.parent,
            sealed=sealed,
            identities=sorted(identities),
            model=model,
            manifest_hash=fingerprint(expected),
            trials_hash=(
                None
                if "invalid_trial" in issues
                else fingerprint([Trial.model_validate(r).model_dump() for r in trials])
            ),
            **split_ids,
            **report,
        )
        return report

    def approve(self, version_id: str, *, head: Head, actor: str, reason: str) -> Head:
        return self._manual(version_id, head, actor, reason, "approved", "approve")

    def rollback(
        self,
        version_id: str,
        *,
        head: Head,
        actor: str,
        reason: str,
        branch: str = "approved",
    ) -> Head:
        return self._manual(version_id, head, actor, reason, branch, "rollback")

    def _manual(self, target, head, actor, reason, branch, action) -> Head:
        if not actor.strip() or not reason.strip() or target == head.version_id:
            raise ValueError("manual action requires an actor, reason and change")
        with self._db(write=True) as db:
            _check(db, branch, head)
            ancestor, cursor = head.version_id, target
            if action == "rollback":
                ancestor, cursor = target, head.version_id
            _get(db, ancestor)
            while cursor != ancestor:
                version = _get(db, cursor)
                if not version.parent:
                    raise ValueError("version does not belong to this lineage")
                if action == "approve":
                    decision = _decision(db, cursor, "review")
                    final = decision.get("sealed") or _decision(
                        db, cursor, "finalize"
                    ).get("eligible")
                    if not decision.get("eligible") or not final:
                        raise ValueError("missing successful final review")
                cursor = version.parent
            new = _advance(db, head, target)
            _log(
                db,
                action,
                branch,
                target,
                actor=actor,
                reason=reason,
                previous=head.version_id,
                revision=new.revision,
            )
            return new

    def history(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT seq,occurred_at,action,branch,version,details "
                "FROM rsi_history ORDER BY seq"
            )
            return [
                dict(
                    seq=seq,
                    occurred_at=stamp,
                    action=action,
                    branch=branch,
                    version_id=version,
                    **json.loads(details),
                )
                for seq, stamp, action, branch, version, details in rows
            ]
