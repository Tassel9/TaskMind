"""Local ledger of independent decisions, isolated from chat and Core.

One protected document per OS user, database and workspace. The view is derived
from the surviving evidence on every read, including after expiry or deletion.
V5 keeps keyed replay markers in SQLite beyond the bounded evidence window.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
import unicodedata
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app.memory.profile import _Cipher, _WindowsDPAPI

from .diagnostics import note

_WINDOW = 90 * 86400
_MAX_FIELDS = 128
_MAX_RECEIPTS = 4096
_INVALID = "偏好参数无效。"
_STALE = "偏好已变更，请刷新后重试。"
_UNAVAILABLE = "本机偏好存储不可用。"


class PreferenceError(Exception):
    """Safe for display. Never include field names, values or underlying errors."""


class PreferenceConflict(PreferenceError):
    """An earlier observation or user edit won the compare-and-swap."""


def _check(text: str, limit: int = 128) -> str:
    if (
        type(text) is not str
        or not text.strip()
        or len(text) > limit
        or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in text)
    ):
        raise PreferenceError(_INVALID)
    return text.strip()


def _expect(current: int, expected: int) -> None:
    if type(expected) is not int or expected != current:
        raise PreferenceConflict(_STALE)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


class _Observation(dict):
    """Transaction outcome for the host. Never part of a serialized snapshot."""

    def __init__(self, snapshot: dict, committed: bool):
        super().__init__(snapshot)
        self.committed = committed


class _Fences:
    """Durable, opaque replay markers outside the bounded decision window.

    The per-partition random key lives only in the encrypted document. Markers
    contain no reversible identifiers, values, labels or links to one another.
    Claims commit or roll back in the same SQLite transaction as the document.
    """

    def __init__(self, db: sqlite3.Connection, key: str):
        self.db = db
        self.key = bytes.fromhex(key)

    def _token(self, kind: str, identity: str) -> bytes:
        return hmac.digest(self.key, (kind + "\0" + identity).encode(), "sha256")

    def seen(self, kind: str, identity: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM preference_fences WHERE token=?",
                (self._token(kind, identity),),
            ).fetchone()
            is not None
        )

    def claim(self, kind: str, identity: str) -> bool:
        return (
            self.db.execute(
                "INSERT OR IGNORE INTO preference_fences(token) VALUES (?)",
                (self._token(kind, identity),),
            ).rowcount
            == 1
        )


def _choice(value: dict) -> dict:
    if type(value) is not dict or value.keys() != {"spans", "selected"}:
        raise PreferenceError(_INVALID)
    spans, selected = value["spans"], value["selected"]
    if not (
        type(spans) is list
        and 2 <= len(spans) <= 10
        and type(selected) is int
        and 1 <= selected <= len(spans)
    ):
        raise PreferenceError(_INVALID)
    end = 0
    for span in spans:
        if not (
            type(span) is list
            and len(span) == 2
            and all(type(x) is int for x in span)
            and end <= span[0] < span[1] <= 2000
        ):
            raise PreferenceError(_INVALID)
        end = span[1]
    return dict(spans=[s.copy() for s in spans], selected=selected)


def _evidence(data: dict | None) -> dict:
    if data is None:
        return {}
    if type(data) is not dict or data.keys() - {
        "parent",
        "origin",
        "attempt",
        "object_id",
        "choice",
        "choice_set",
    }:
        raise PreferenceError(_INVALID)
    clean = {}
    for key, value in data.items():
        if key == "choice":
            if not data.get("parent") or data.get("origin") != "independent":
                raise PreferenceError(_INVALID)
            clean[key] = _choice(value)
        elif key == "choice_set":
            if (
                not data.get("choice")
                or type(value) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", value)
            ):
                raise PreferenceError(_INVALID)
            clean[key] = value
        elif key == "attempt":
            if type(value) is not int or not 0 <= value < 2**31:
                raise PreferenceError(_INVALID)
            clean[key] = value
        elif key == "parent" and value == "":
            clean[key] = ""
        else:
            clean[key] = _check(value, 64 if key == "origin" else 256)
    return clean


def _alias(data: dict | None) -> dict | None:
    if data is None:
        return None
    if type(data) is not dict or data.keys() != {"scope", "field"}:
        raise PreferenceError(_INVALID)
    return {key: _check(data[key]) for key in ("scope", "field")}


def _keywords(data: list[str], *, empty: bool = False) -> list[str]:
    if type(data) is not list or len(data) > 4 or (not empty and not data):
        raise PreferenceError(_INVALID)
    return list(dict.fromkeys(_check(term, 40) for term in data))


def _situation(data: dict) -> dict:
    """Keep only the host-verified facts attached to this particular vote."""
    if (
        type(data) is not dict
        or data.keys() != {"audience", "purpose", "object", "conditions"}
        or type(data["audience"]) is not str
        or data["audience"] != "self"
    ):
        raise PreferenceError(_INVALID)
    result = {
        "audience": "self",
        "conditions": _keywords(data["conditions"], empty=True),
    }
    for key in ("purpose", "object"):
        value = data[key]
        result[key] = "" if type(value) is str and not value else _check(value, 40)
    return result


def _aliases(item: dict) -> list[dict]:
    aliases = list(item.get("blocked_aliases", ()))
    for event in item["events"]:
        alias = event.get("alias")
        if alias and alias not in aliases:
            aliases.append(alias)
    return aliases


def _stop(item: dict) -> None:
    aliases = _aliases(item)
    if aliases:
        item["blocked_aliases"] = aliases
    item.pop("exclusions", None)
    item.update(events=[], disabled=True, auto_paused=False)


def _decision(event: dict) -> tuple[str, str]:
    return (event["task"], event.get("evidence", {}).get("object_id", ""))


def _strategies(recent: list[dict]) -> list[str]:
    """All rules predict the latest value. Eligibility never authorizes use."""
    if not recent or recent[-1]["kind"] not in ("choose", "correct"):
        return []
    value = recent[-1]["value"]
    if sum(e["value"] == value for e in recent) >= 3:
        return ["L1", "L2a", "L2b"]
    if len(recent) >= 2 and all(
        e["value"] == value and e["kind"] == "correct" for e in recent[-2:]
    ):
        return ["L1", "L2b"]
    return ["L1"]


def _view(item: dict, *, enabled: bool = True, contextual: bool = True) -> dict:
    recent = item["events"][-4:]
    last = recent[-1] if recent else {}
    value = last.get("value", "")
    votes = [e["kind"] for e in recent if e["value"] == value]
    declared = last.get("kind") == "declare"
    strategies = _strategies(recent)
    if item.get("disabled"):
        state = "disabled"
    elif (
        item.get("paused")
        or item.get("review")
        or (declared and item.get("auto_paused"))
    ):
        state = "paused"
    elif declared or "L2b" in strategies:
        state = "active"
    else:
        state = "observing"
    result = {
        "id": item["id"],
        "scope": item["scope"],
        "field": item["field"],
        "revision": item["revision"],
        "value": value,
        "source": "declared" if declared else "inferred",
        "state": state,
        "auto_paused": item.get("auto_paused", False),
        "strategies": strategies
        if enabled and state in ("active", "observing")
        else [],
        "support": votes.count("choose") + votes.count("correct") + int(declared),
        "choices": votes.count("choose"),
        "corrections": votes.count("correct"),
        "updated_at": item["updated_at"],
    }
    aliases = _aliases(item)
    if aliases:
        result["aliases"] = aliases
    situations = [
        e.get("evidence", {}).get("situation", {})
        for e in recent
        if e["value"] == value and e["kind"] in ("declare", "choose", "correct")
    ]
    if contextual:
        if any(situations):
            result["situations"] = situations
        # Require agreement across the entire surviving decision window.
        # Older, mixed, corrected or conditional histories never qualify.
        digest = last.get("evidence", {}).get("choice_set")
        if (
            digest
            and enabled
            and state == "active"
            and len(recent) >= 3
            and result["choices"] == len(recent)
            and all(e.get("evidence", {}).get("choice_set") == digest for e in recent)
            and all(
                s
                == dict(
                    audience="self", object=item["scope"], purpose="", conditions=[]
                )
                for s in situations
            )
        ):
            result["choice_set"] = digest
        if item.get("exclusions"):
            # Independent sources can confirm the same exclusion. Do not
            # disclose their identities or counts to the applicability checker.
            result["exclusions"] = [
                list(terms)
                for terms in dict.fromkeys(
                    tuple(x["terms"]) for x in item["exclusions"]
                )
            ]
    elif any(situations) or item.get("exclusions"):
        # A legacy reader cannot enforce these restrictions. Rollback is a
        # read-time veto, never a destructive migration of user state.
        result.update(state="paused", strategies=[])
    return result


def _apply(item: dict, event: dict, *, independent: bool = False) -> None:
    events = item["events"]
    value, kind = event["value"], event["kind"]
    previous = _view(item)
    if kind == "declare":
        # A replacement is permanent. Deleting its source cannot revive the old one.
        item["events"] = [event]
        item["paused"] = False
        item["auto_paused"] = False
        item.pop("review", None)
    elif previous["source"] == "declared":
        # Inferred behaviour may suspend an explicit rule, never rewrite it.
        if kind == "reject" or kind == "correct" and value != previous["value"]:
            item["paused"] = True
    elif kind == "reject":
        item["events"] = [event]
        item["paused"] = True
    else:
        if previous["state"] == "active" and value != previous["value"]:
            item["paused"] = True
            if kind == "correct":
                events = []
        # Revisions of one task replace its vote even across runs or sessions.
        decision = _decision(event)
        votes = [
            e for e in events if _decision(e) != decision and e["kind"] != "reject"
        ]
        item["events"] = votes[-15:] + [event]
        if "L2b" in _strategies(item["events"][-4:]):
            if independent:
                item.pop("review", None)
            if not item.get("review"):
                item["paused"] = False


def _active_rules(doc: dict) -> dict[str, dict]:
    # Local and transaction-scoped. Include manual pauses so resuming a rule
    # later cannot silently extend its scope after removing an exception.
    return {
        key: row
        for key, item in doc["items"].items()
        if (row := _view(item))["state"] == "active"
    }


def _terms(label: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKC", label).casefold()
    return tuple(re.findall(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+", text))


def _broader(parent: dict, child: dict) -> bool:
    """Detect a shared attribute with a qualified scope, including known names."""
    if parent["value"] == child["value"]:
        return False
    for p in (parent, *parent.get("aliases", ())):
        for c in (child, *child.get("aliases", ())):
            if _terms(p["field"]) != _terms(c["field"]):
                continue
            outer, inner = _terms(p["scope"]), _terms(c["scope"])
            if not outer or len(outer) >= len(inner):
                continue
            # Qualifiers can precede, interrupt or follow the base scope. Match
            # complete tokens in order, never a partial word or shared prefix.
            remaining = iter(inner)
            if all(term in remaining for term in outer):
                return True
    return False


def _review_exposed_rules(doc: dict, before: dict[str, dict]) -> None:
    """Withdrawal of a narrower exception must not broaden an older rule."""
    if len(before) < 2:
        return
    after = _active_rules(doc)
    lost = [
        row
        for key, row in before.items()
        if key not in after or row.get("aliases") != after[key].get("aliases")
    ]
    while lost:
        child = lost.pop()
        for key, parent in before.items():
            if key not in after or key == child["id"] or not _broader(parent, child):
                continue
            surviving = after.get(child["id"])
            if surviving and _broader(after[key], surviving):
                continue
            # Keep no withdrawn scope, value or source ID on another item.
            doc["items"][key].update(
                review=True, paused=True, revision=doc["revision"] + 1
            )
            del after[key]
            lost.append(parent)
            note("write", "withdrawn_scope_review")


def _scope_changed(before: dict, after: dict) -> bool:
    """A withdrawn source must not relax the conditions of the surviving rule."""
    if after.get("choice_set") and before.get("choice_set") != after["choice_set"]:
        return True
    if before.get("exclusions") != after.get("exclusions"):
        if {tuple(t) for t in before.get("exclusions", ())} - {
            tuple(t) for t in after.get("exclusions", ())
        }:
            return True
    if not before.get("situations") and not after.get("situations"):
        return False

    # Source deletion can also shift a previously hidden fifth decision into
    # the four-vote window. Retain permission only for the same set of
    # situations. Repeated identical observations need no extra confirmation.
    def profiles(row: dict) -> set[str]:
        return {json.dumps(s, sort_keys=True) for s in row.get("situations", ())}

    return profiles(before) != profiles(after)


def _prune(
    doc: dict,
    now: float,
    conversation: str | None = None,
    *,
    v5: bool = False,
    withdrawn: dict | None = None,
) -> bool:
    changed = False
    rules = {}
    for key, item in list(doc["items"].items()):
        events = item["events"]
        kept = [
            e
            for e in events
            if e is not withdrawn
            and e["conversation"] != conversation
            and (e["kind"] == "declare" or e["at"] > now - _WINDOW)
        ]
        exclusions = item.get("exclusions", [])
        surviving = [
            x
            for x in exclusions
            if x["conversation"] != conversation and x["at"] > now - _WINDOW
        ]
        if kept != events or surviving != exclusions:
            if v5 and not changed and len(doc["items"]) > 1:
                rules = _active_rules(doc)
            changed = True
            # An opt-out survives expiry and conversation removal, without
            # retaining a single vote, value or reference to a deleted source.
            if not kept and not item.get("auto_paused"):
                del doc["items"][key]
            else:
                before = _view(item) if v5 else None
                if kept and surviving:
                    item["exclusions"] = surviving
                else:
                    item.pop("exclusions", None)
                item.update(
                    events=kept,
                    revision=doc["revision"] + 1,
                    updated_at=kept[-1]["at"] if kept else now,
                )
                if before is not None:
                    after = _view(item)
                    # Compare latent permission, independent of global opt-in.
                    # Deletion cannot promote a previously unqualified direction.
                    if (
                        after["state"] == "active"
                        and (
                            before["state"] != "active"
                            or before["value"] != after["value"]
                        )
                    ) or (kept and _scope_changed(before, after)):
                        item.update(review=True, paused=True)
                        note("write", "withdrawal_review")
    _review_exposed_rules(doc, rules)
    return changed


class PreferenceStore:
    def __init__(
        self,
        database: Path,
        workspace: Path,
        *,
        cipher: _Cipher | None = None,
        clock: Callable[[], float] = time.time,
        v5: bool = False,
    ) -> None:
        self.database = Path(database).expanduser().resolve()
        self.workspace = Path(workspace).expanduser().resolve()
        self._clock = clock
        self._cipher = cipher
        self._owner: bytes | None = None
        self.v5 = v5

    @property
    def partition(self) -> str:
        if self._owner is None:
            raise PreferenceError(_UNAVAILABLE)
        return self._owner.hex()

    def _lineage_entropy(self) -> bytes:
        if self._owner is None or self._cipher is None:
            raise PreferenceError(_UNAVAILABLE)
        return hashlib.sha256(b"TaskMind/lineage/v5\0" + self._owner).digest()

    def seal_lineage(self, data: dict) -> bytes:
        """Protect host-side turn references with a distinct encryption context."""
        if type(data) is not dict:
            raise PreferenceError(_INVALID)
        try:
            raw = json.dumps(
                data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
            entropy = self._lineage_entropy()
            return self._cipher.protect(raw, entropy)
        except Exception:
            raise PreferenceError(_UNAVAILABLE) from None

    def open_lineage(self, blob: bytes) -> dict:
        try:
            entropy = self._lineage_entropy()
            data = json.loads(self._cipher.unprotect(blob, entropy))
            if type(data) is not dict:
                raise PreferenceError(_UNAVAILABLE)
            return data
        except Exception:
            raise PreferenceError(_UNAVAILABLE) from None

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize)

    def _initialize(self) -> None:
        self._owner = None
        try:
            cipher = self._cipher if self._cipher is not None else _WindowsDPAPI()
            owner = bytes.fromhex(
                _digest(
                    "TaskMind/preferences/v1",
                    cipher.owner,
                    os.path.normcase(self.database),
                    os.path.normcase(self.workspace),
                )
            )
            probe = cipher.protect(b"ready", owner)
            if probe == b"ready" or cipher.unprotect(probe, owner) != b"ready":
                raise PreferenceError(_UNAVAILABLE)
            self.database.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.database)) as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS preference_state ("
                    "owner BLOB PRIMARY KEY, encrypted BLOB NOT NULL) WITHOUT ROWID"
                )
            self._owner = owner
            self._cipher = cipher
        except Exception:
            raise PreferenceError(_UNAVAILABLE) from None

    def _transaction(
        self,
        mutate: Callable[[dict, float, _Fences | None], bool] | None = None,
        still_connected: Callable[[], bool] | None = None,
    ) -> dict:
        owner, cipher = self._owner, self._cipher
        if owner is None or cipher is None:
            raise PreferenceError(_UNAVAILABLE)
        try:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT encrypted FROM preference_state WHERE owner=?", (owner,)
                ).fetchone()
                doc = (
                    json.loads(cipher.unprotect(row[0], owner))
                    if row
                    else {
                        "revision": 0,
                        "enabled": False,
                        "auto_apply": False,
                        "items": {},
                        "receipts": [],
                    }
                )
                # Roll back decision algorithms independently of user controls,
                # replay fences and withdrawals. A legacy-only DB stays untouched.
                upgrading = self.v5 and "fence_key" not in doc
                if upgrading:
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS preference_fences ("
                        "token BLOB PRIMARY KEY) WITHOUT ROWID"
                    )
                    doc["fence_key"] = os.urandom(32).hex()
                fences = _Fences(db, doc["fence_key"]) if "fence_key" in doc else None
                now = self._clock()
                expired = _prune(doc, now, v5=fences is not None)
                if expired:
                    doc["revision"] += 1
                changed = mutate(doc, now, fences) if mutate else False
                if changed:
                    doc["revision"] += 1
                if changed or expired or upgrading:
                    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
                    encrypted = cipher.protect(raw.encode(), owner)
                    db.execute(
                        "INSERT OR REPLACE INTO preference_state VALUES (?,?)",
                        (owner, encrypted),
                    )
                if still_connected is not None and not still_connected():
                    raise PreferenceError("桌面会话已断开。")
                return {
                    "revision": doc["revision"],
                    "enabled": doc["enabled"],
                    "auto_apply": doc["enabled"] and doc.get("auto_apply", False),
                    "items": [
                        _view(item, enabled=doc["enabled"], contextual=self.v5)
                        for item in doc["items"].values()
                    ],
                }
        except PreferenceError:
            raise
        except Exception:
            raise PreferenceError(_UNAVAILABLE) from None

    async def snapshot(self) -> dict:
        return await asyncio.to_thread(self._transaction)

    async def evidence(
        self,
        item_id: str,
        expected_revision: int,
        *,
        still_connected: Callable[[], bool] | None = None,
    ) -> dict:
        """Desktop-only projection. Never expose the task or conversation IDs.

        Positions run backwards from the newest event in this exact revision.
        They are useless after a concurrent change, expiry or source deletion.
        """
        rows = []

        def inspect(doc: dict, now: float, fences: _Fences | None) -> bool:
            _expect(doc["revision"], expected_revision)
            item = doc["items"].get(item_id)
            if not self.v5 or not item or item.get("disabled"):
                raise PreferenceConflict(_STALE)
            current = _view(item)["value"]
            for position, event in enumerate(reversed(item["events"]), 1):
                if event["kind"] not in ("choose", "correct"):
                    continue
                choice = event.get("evidence", {}).get("choice")
                row = {
                    "position": position,
                    "kind": event["kind"],
                    "at": event["at"],
                    "value": event["value"],
                    "supporting": position <= 4 and event["value"] == current,
                }
                if choice:
                    row.update(
                        selected=choice["selected"],
                        option_count=len(choice["spans"]),
                    )
                rows.append(row)
            return False

        await asyncio.to_thread(self._transaction, inspect, still_connected)
        return {"item_id": item_id, "revision": expected_revision, "events": rows}

    async def has_input(self, input_id: str) -> bool:
        """Check the committed partition-wide fence after an interrupted reply."""
        identity = _check(input_id, 256)
        found = False

        def lookup(doc: dict, now: float, fences: _Fences | None) -> bool:
            nonlocal found
            found = bool(fences and fences.seen("input", identity))
            return False

        await asyncio.to_thread(self._transaction, lookup)
        return found

    async def change(
        self,
        action: str,
        expected_revision: int,
        item_id: str | None = None,
        *,
        evidence_position: int | None = None,
        still_connected: Callable[[], bool] | None = None,
    ) -> dict:
        def change(doc: dict, now: float, fences: _Fences | None) -> bool:
            _expect(doc["revision"], expected_revision)
            if action == "withdraw":
                item = doc["items"].get(item_id)
                if (
                    not self.v5
                    or not item
                    or item.get("disabled")
                    or type(evidence_position) is not int
                    or not 1 <= evidence_position <= len(item["events"])
                ):
                    raise PreferenceConflict(_STALE)
                event = item["events"][-evidence_position]
                if event["kind"] not in ("choose", "correct"):
                    raise PreferenceConflict(_STALE)
                # Keep replay markers and enforce the same anti-promotion
                # and scope protections as deletion of a source conversation.
                return _prune(doc, now, v5=True, withdrawn=event)
            if evidence_position is not None:
                raise PreferenceError(_INVALID)
            rules = (
                _active_rules(doc) if fences and action in ("forget", "stop") else {}
            )
            if action in ("enable", "disable") and item_id is None:
                doc["enabled"] = action == "enable"
                if action == "disable":
                    doc["auto_apply"] = False
            elif action in ("auto_on", "auto_off") and item_id is None:
                if action == "auto_on" and not doc["enabled"]:
                    raise PreferenceConflict(_STALE)
                doc["auto_apply"] = action == "auto_on"
            elif (
                action in ("forget", "stop", "resume", "pause_auto", "allow_auto")
                and item_id
            ):
                item = doc["items"].get(item_id)
                if not item or (action == "resume") != bool(item.get("disabled")):
                    raise PreferenceConflict(_STALE)
                if action in ("pause_auto", "allow_auto"):
                    resuming_pause = action == "allow_auto" and item.get("auto_paused")
                    if _view(item)["source"] != "inferred" and not resuming_pause:
                        raise PreferenceConflict(_STALE)
                    # A control change must not count as user evidence or refresh
                    # its clock, nor may it clear an evidence-based suspension.
                    item.update(
                        auto_paused=action == "pause_auto", revision=doc["revision"] + 1
                    )
                    if action == "allow_auto" and not item["events"]:
                        del doc["items"][item_id]
                elif action == "stop":
                    _stop(item)
                    item.update(updated_at=now, revision=doc["revision"] + 1)
                else:
                    del doc["items"][item_id]
            else:
                raise PreferenceError(_INVALID)
            _review_exposed_rules(doc, rules)
            return True

        return await asyncio.to_thread(self._transaction, change, still_connected)

    async def observe(
        self,
        *,
        expected_revision: int,
        conversation_id: str,
        input_id: str,
        task_id: str,
        scope: str,
        field: str,
        value: str,
        kind: str,
        still_connected: Callable[[], bool] | None = None,
        evidence: dict | None = None,
        alias: dict | None = None,
        situation: dict | None = None,
    ) -> dict:
        if kind not in ("choose", "correct", "declare", "reject", "stop", "forget"):
            raise PreferenceError(_INVALID)
        scope, field = _check(scope), _check(field)
        value = _check(value) if kind in ("choose", "correct", "declare") else ""
        conversation = _check(conversation_id, 256)
        task = _check(task_id, 256)
        identity = _check(input_id, 256)
        receipt = _digest(identity, scope, field)
        provenance = _evidence(evidence) if self.v5 else {}
        if situation is not None:
            if not self.v5 or kind not in ("choose", "correct", "declare"):
                raise PreferenceError(_INVALID)
            provenance["situation"] = _situation(situation)
        if "choice" in provenance and kind != "choose":
            raise PreferenceError(_INVALID)
        verified_alias = _alias(alias) if self.v5 else None
        committed = False

        def observe(doc: dict, now: float, fences: _Fences | None) -> bool:
            nonlocal committed
            if (
                not doc["enabled"]
                or receipt in doc["receipts"]
                or _digest(conversation) in doc.get("deleted", ())
                or (
                    fences
                    and (
                        fences.seen("conversation", conversation)
                        or fences.seen("input", identity)
                    )
                )
            ):
                note("write", "duplicate_or_unavailable")
                return False
            _expect(doc["revision"], expected_revision)
            if fences:
                fences.claim("input", identity)
            items = doc["items"]
            label = {"scope": scope, "field": field}
            matches = [
                i
                for i in items.values()
                if (i["scope"], i["field"]) == (scope, field)
                or (fences and label in _aliases(i))
            ]
            if len(matches) > 1:
                raise PreferenceConflict(_STALE)
            item = matches[0] if matches else None
            if verified_alias and any(
                (i["scope"], i["field"])
                == (verified_alias["scope"], verified_alias["field"])
                or verified_alias in _aliases(i)
                for i in items.values()
                if i is not item
            ):
                raise PreferenceConflict(_STALE)
            if item is None:
                if kind in ("forget", "reject"):
                    note("write", "missing_target")
                    return False
                if len(items) >= _MAX_FIELDS:
                    note("write", "capacity")
                    raise PreferenceError("偏好容量已满，请先清理未使用的记录。")
                item = {"id": uuid4().hex, "scope": scope, "field": field, "events": []}
            elif item.get("disabled"):
                note("write", "stopped")
                return False
            elif (
                not self.v5
                and kind not in ("forget", "stop")
                and (
                    item.get("exclusions")
                    or any("situation" in e.get("evidence", {}) for e in item["events"])
                )
            ):
                note("write", "context_required")
                return False
            if fences and kind in ("choose", "correct", "reject"):
                prior = _view(item) if item["events"] else None
                if (
                    prior
                    and prior["source"] == "declared"
                    and (
                        item.get("paused")
                        or item.get("review")
                        or kind == "choose"
                        or (kind == "correct" and value == prior["value"])
                    )
                ):
                    # Claim this input but don't refresh or relabel an explicit
                    # rule when no vote, suspension or replacement was recorded.
                    note("write", "declaration_unchanged")
                    return False
            event = {
                "task": task,
                "conversation": conversation,
                "kind": kind,
                "value": value,
                "at": now,
            }
            if provenance:
                event["evidence"] = provenance
            canonical = (item["scope"], item["field"])
            if (
                verified_alias
                and (verified_alias["scope"], verified_alias["field"]) != canonical
            ):
                event["alias"] = verified_alias
            elif fences and canonical != (scope, field):
                event["alias"] = label
            decision = _decision(event)
            previous = next(
                (e for e in item["events"] if _decision(e) == decision), None
            )
            repeated = previous is not None
            independent = False
            if fences and kind in ("choose", "correct"):
                # A discarded decision must not return after pruning, rejection,
                # or a later edit simply because a new transport ID was assigned.
                fresh = fences.claim("decision", _digest(*canonical, *decision))
                if not fresh and not repeated:
                    note("write", "retired_decision")
                    return False
                if repeated and previous["kind"] == kind and previous["value"] == value:
                    note("write", "same_decision")
                    return False
                independent = self.v5 and fresh and not repeated
            rules = _active_rules(doc) if fences and kind in ("forget", "stop") else {}
            items[item["id"]] = item
            item.update(updated_at=now, revision=doc["revision"] + 1)
            if kind == "forget":
                del items[item["id"]]
            elif kind == "stop":
                _stop(item)
            else:
                keep_pause = bool(fences and item.get("auto_paused"))
                _apply(item, event, independent=independent)
                if keep_pause:
                    item["auto_paused"] = True
                view = _view(item)
                note(
                    "write",
                    "updated",
                    support=view["support"],
                    active=view["state"] == "active",
                    same_task=repeated,
                )
            _review_exposed_rules(doc, rules)
            # Opaque replay receipts survive field deletion; they contain no values.
            doc["receipts"] = doc["receipts"][1 - _MAX_RECEIPTS :] + [receipt]
            committed = True
            return True

        snapshot = await asyncio.to_thread(self._transaction, observe, still_connected)
        return _Observation(snapshot, committed) if self.v5 else snapshot

    async def exclude_context(
        self,
        *,
        expected_revision: int,
        conversation_id: str,
        input_id: str,
        item_id: str,
        item_revision: int,
        terms: list[str],
        still_connected: Callable[[], bool] | None = None,
    ) -> _Observation:
        """Narrow a single applied rule without voting for any direction."""
        if not self.v5:
            raise PreferenceError(_INVALID)
        conversation = _check(conversation_id, 256)
        identity = _check(input_id, 256)
        key = _check(item_id, 256)
        words = _keywords(terms)
        committed = False

        def exclude(doc: dict, now: float, fences: _Fences | None) -> bool:
            nonlocal committed
            if (
                not doc["enabled"]
                or not fences
                or _digest(conversation) in doc.get("deleted", ())
                or fences.seen("conversation", conversation)
                or fences.seen("input", identity)
            ):
                note("write", "duplicate_or_unavailable")
                return False
            _expect(doc["revision"], expected_revision)
            item = doc["items"].get(key)
            if item is None:
                raise PreferenceConflict(_STALE)
            _expect(item["revision"], item_revision)
            if _view(item)["state"] != "active" or item.get("auto_paused"):
                note("write", "inactive_exclusion")
                return False
            fences.claim("input", identity)
            exclusions = item.setdefault("exclusions", [])
            if any(
                x["conversation"] == conversation and x["terms"] == words
                for x in exclusions
            ):
                note("write", "duplicate_exclusion")
                return False
            # Never evict a restriction just to make room for another one.
            if len(exclusions) >= _MAX_FIELDS:
                item.update(review=True, paused=True)
                note("write", "exclusion_capacity")
            else:
                exclusions.append(dict(conversation=conversation, terms=words, at=now))
                note("write", "context_excluded")
            item["revision"] = doc["revision"] + 1
            committed = True
            return True

        snapshot = await asyncio.to_thread(self._transaction, exclude, still_connected)
        return _Observation(snapshot, committed)

    async def delete_conversation(self, conversation_id: str) -> None:
        conversation = _check(conversation_id, 256)

        def delete(doc: dict, now: float, fences: _Fences | None) -> bool:
            if fences and not fences.claim("conversation", conversation):
                return False
            removed = _prune(doc, now, conversation, v5=fences is not None)
            # Fence a pending observation even when the first event is in flight.
            if not doc["enabled"] and not removed:
                return False
            key = _digest(conversation)
            deleted = doc.setdefault("deleted", [])
            if key in deleted:
                return False
            doc["deleted"] = deleted[1 - _MAX_RECEIPTS :] + [key]
            return True

        await asyncio.to_thread(self._transaction, delete)
