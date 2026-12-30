"""Verified user turns, evidence attribution and on-demand preference resolution.

The desktop supplies a reference to a displayed reply. The host checks it under
the conversation lock. No user, tool or model can set the trial flag by RPC.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from app.models.registry import ModelAdapterRegistry
from app.models.types import Message, MessageRole

from . import (
    delivery,
    execution,
    feedback,
    lineage,
    literal_choices,
    policy,
    redisplay,
    signals,
    situations,
)
from .diagnostics import note
from .store import PreferenceConflict, PreferenceError, PreferenceStore

if TYPE_CHECKING:
    from app.agent.choice_route import Route
    from app.agent.result import AgentResult
    from app.conversation.store import SQLiteConversationStore

    from .mandate import Mandate

logger = logging.getLogger(__name__)


class DuplicateInput(Exception):
    """The client resent an already committed turn."""


def _fingerprint(text: str) -> str:
    return sha256(re.sub(r"[\W_]+", "", text.casefold()).encode()).hexdigest()


def _catalog(items: list[dict], query: str) -> list[dict]:
    # Resolve semantics from labels only. Never send profiles, votes or the
    # values of unrelated preferences to the classifier.
    def score(item: dict) -> tuple[int, float]:
        label = item["scope"] + item["field"]
        return (len(set(label) & set(query)), item["updated_at"])

    return sorted(items, key=score, reverse=True)[:12]


def _visible(history: Sequence[Message]) -> tuple[str, str]:
    if len(history) < 2:
        return "", ""
    user, reply = history[-2:]
    if (
        user.role != MessageRole.USER
        or user.name
        or reply.role != MessageRole.ASSISTANT
        or reply.tool_calls
    ):
        return "", ""
    return user.content or "", reply.content or ""


def _links_to_use(
    anchor: dict, target: dict | None, text: str, items: list[dict]
) -> bool:
    """A correction of a personalized answer must refer to a current use."""
    if not target:
        return False
    try:
        refs = json.loads(anchor.get("usage_refs") or "{}")
    except (ValueError, TypeError):
        return False
    if not isinstance(refs, dict) or refs.get(target["id"]) != target["revision"]:
        return False
    # When two habits contributed, feedback must identify the affected one.
    if len(refs) == 1:
        return True
    used = [r for r in items if r["id"] in refs]
    if len(used) != len(refs) or any(refs[r["id"]] != r["revision"] for r in used):
        return False
    named = [
        r["id"]
        for r in used
        if any(r[key] in text for key in ("field", "value") if r[key])
    ]
    return named == [target["id"]]


def _control_target(
    text: str, target: dict, items: list[dict], anchor: dict | None
) -> bool:
    """An instruction to edit the answer is not a memory control."""
    if not re.search(
        r"习惯|偏好|记忆|记住|记得|别学|学习|忘记|忘掉|forget|preference", text, re.I
    ):
        return False
    named = [row for row in items if row["field"] in text or row["value"] in text]
    if any(row["scope"] in text for row in named):
        named = [row for row in named if row["scope"] in text]
    if named:
        return named == [target]
    return bool(anchor and _links_to_use(anchor, target, text, items))


def label_preview(snapshot: dict) -> dict[str, int]:
    """Read-only assessment of the existing projection. No implicit relabelling."""
    result = {"retained": 0, "review": 0, "inactive": 0, "conflicting": 0}
    fields = set()
    for row in snapshot["items"]:
        key = (row["scope"], row["field"])
        if row["state"] in ("disabled", "paused") or row["auto_paused"]:
            bucket = "inactive"
        elif key in fields:
            bucket = "conflicting"
        elif not signals.usable_labels(*key):
            bucket = "review"
        else:
            bucket = "retained"
        fields.add(key)
        result[bucket] += 1
    return result


@dataclass
class PreferenceService:
    store: PreferenceStore
    registry: ModelAdapterRegistry
    provider: str | None
    model: str | None
    trial: bool = False
    # Evaluation-only, never set by a chat RPC. No background API spending
    # in observation mode without a collector explicitly requesting it.
    shadow_enabled: bool = False
    # Candidate matching is evaluated on isolated hosts, never enabled by a
    # chat message, a model proposal, or a client-provided RPC flag.
    attribute_matching: bool = False
    # The expanded first-pass extraction contract is isolated from desktop
    # operation. Both paths share the same evidence and source checks.
    detailed_extraction: bool = False
    # The desktop host selects this stack for lineage-aware partitions.
    p2: bool = False
    p3: bool = False
    # A host option. RPC requests cannot change the execution policy.
    execution: Literal["off", "guard", "e2"] = "off"
    _predictions: dict[str, asyncio.Task] = field(default_factory=dict, init=False)

    def shadow(self, input_id: str, text: str, candidates: list[dict], revision: int):
        """Freeze the pre-answer view. No callback into chat, memory or tools."""

        async def collect() -> dict:
            try:
                if self.p2 and self.store.v5:
                    p = await situations.predict(self, text, candidates)
                else:
                    p = await policy.predict(
                        self.registry,
                        self.provider,
                        self.model,
                        text,
                        candidates,
                        attributes=self.attribute_matching,
                    )
                return p.record(revision)
            except Exception:
                return policy.Prediction("error").record(revision)

        while len(self._predictions) >= 64:
            self._predictions.pop(next(iter(self._predictions))).cancel()
        self._predictions[input_id] = asyncio.create_task(collect(), context=Context())

    async def shadow_result(self, input_id: str) -> dict | None:
        task = self._predictions.pop(input_id.replace("-", ""), None)
        return await task if task else None

    async def close(self) -> None:
        tasks = list(self._predictions.values())
        self._predictions.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


@dataclass
class PreferenceTurn:
    service: PreferenceService
    conversation_id: str
    input_id: str
    reply_to: str | None
    connected: Callable[[], bool]
    status: str = "disabled"
    event: str | None = None
    selected: list[dict] = field(default_factory=list)
    task_id: str = ""
    result_id: str | None = None
    revision: int = -1
    record: bool = False
    work: lineage.Work | None = None
    feedback_guard: bool = False
    choice: execution.DecisionSpec | None = None
    mandate: Mandate | None = None
    routing: Route | None = None
    source_request: str = ""
    scoped_ids: set[str] = field(default_factory=set, init=False)

    def _allows_match(self, p2: bool) -> bool:
        if self.routing and self.routing.withhold:
            return False
        return bool(
            not self.mandate
            or self.mandate.may_apply
            or self.mandate.advice_only
            or (p2 and self.mandate.needs_scope)
        )

    def _checked(self, prediction: policy.Prediction) -> policy.Prediction:
        if self.mandate and self.mandate.needs_scope:
            if prediction.mode != "recommend" or not prediction.ordinary_use:
                note("mandate", "unconfirmed_scope")
                return policy.Prediction()
            self.scoped_ids.update(r["id"] for r in prediction.matches)
            note("mandate", "scope_checked", count=len(prediction.matches))
        return prediction

    @property
    def verifies_delivery(self) -> bool:
        return bool(
            self.service.p3
            and self.service.p2
            and self.service.store.v5
            and self.work
            and self.selected
            and not self.event
            and (self.mandate is None or self.mandate.may_apply)
        )

    @property
    def protects_feedback(self) -> bool:
        """A handled correction need not change the preference ledger."""
        return (
            self.feedback_guard or self.managed or bool(self.work and self.work.handled)
        )

    @property
    def managed(self) -> bool:
        return bool(self.event or self.selected)

    @property
    def inferred(self) -> bool:
        return any(row["source"] == "inferred" for row in self.selected)

    @property
    def decision(self) -> dict:
        return {
            "status": self.status,
            "used": [row["id"] for row in self.selected],
            "event": self.event,
        }

    async def enabled(self) -> bool:
        """Check consent before any routing, including a feasibility check."""
        if not self.connected() or not self.service.store.v5:
            return False
        try:
            snapshot = await self.service.store.snapshot()
        except PreferenceError:
            return False
        return snapshot["enabled"] and self.connected()

    async def prepare(
        self,
        chats: SQLiteConversationStore,
        history: Sequence[Message],
        text: str,
    ) -> None:
        try:
            await self._prepare(chats, history, text)
        except DuplicateInput:
            note("turn", "replayed_input")
            raise
        except Exception as exc:
            if self.work is not None:
                self.work.handled = True
                self.work.origin = (
                    "protocol_error"
                    if isinstance(exc, ValidationError)
                    else "analysis_failed"
                )
                note("attribution", self.work.origin)
            if isinstance(exc, TimeoutError):
                note("turn", "timeout")
            elif isinstance(exc, ValidationError):
                note("turn", "invalid_response")
            elif isinstance(exc, PreferenceConflict):
                note("turn", "revision_conflict")
            else:
                note("turn", "analysis_failed")
            # Optional personalization cannot strand an ordinary request.
            self.selected.clear()
            self.status = "error"
            logger.warning("Preference analysis skipped (%s)", type(exc).__name__)

    async def _prepare(
        self,
        chats: SQLiteConversationStore,
        history: Sequence[Message],
        text: str,
    ) -> None:
        store = self.service.store
        snapshot = await store.snapshot()
        if not snapshot["enabled"] or not self.connected():
            note("turn", "disabled_or_disconnected")
            return
        owner = store.partition
        cid = self.conversation_id
        if await chats.preference_turn(cid, owner, input_id=self.input_id):
            raise DuplicateInput
        self.status = "skipped"
        p2 = store.v5 and self.service.p2
        if store.v5:
            self.feedback_guard = lineage.feedback_intent(text)
        if p2 and situations.correction(text):
            self.feedback_guard = True
        routing = self.routing
        if routing and routing.temporary:
            self.feedback_guard = True
            note("turn", "temporary_override")
            return
        # A time cue on the act of choosing may be omitted for matching
        # only. Receipts, history and the actual request keep the original.
        incidental = bool(
            routing
            and routing.query
            and p2
            and not self.reply_to
            and self.mandate
            and self.mandate.may_apply
        )
        if signals.private_or_unsafe(text) or (
            signals.exception(text) and not incidental
        ):
            note("turn", "temporary" if signals.exception(text) else "excluded")
            return
        self.record = True
        self.task_id = _fingerprint(text)
        self.revision = snapshot["revision"]
        previous, visible = "", ""
        influenced = False
        anchor = await chats.preference_turn(cid, owner) if self.reply_to else None
        if self.reply_to and (not anchor or anchor["result_id"] != self.reply_to):
            # A positional answer cannot be rebound to a stale or foreign turn.
            self.record = False
            note("anchor", "stale")
            return
        if anchor:
            previous, visible = _visible(history)
            if not visible or any(map(signals.private_or_unsafe, (previous, visible))):
                self.record = False
                note("anchor", "unavailable")
                return
            influenced = bool(anchor["influenced"])
        visible_anchor = anchor
        if store.v5:
            from . import controls

            self.work = await lineage.Work.begin(
                store,
                chats,
                cid,
                text,
                anchor,
                source=(previous, visible) if anchor and self.mandate else None,
            )
            if self.work.origin == "source_mismatch":
                self.feedback_guard = True
                self.record = False
                return
            if self.mandate:
                self.source_request = text
            self.work.remember_requirements(text)
            self.task_id = self.work.task
            if await store.has_input(self.input_id):
                # Answer generation may have failed after the feedback committed.
                # Retrying the answer cannot cast another (possibly relabelled) vote.
                self.work.origin = "replayed_feedback"
                self.work.handled = True
                self.work.independent = False
                note("attribution", "replayed_feedback")
                return
            anchor = self.work.linked(anchor)
            if not anchor:
                previous, visible = "", ""
            influenced = bool(self.work.refs)
        note("anchor", "visible" if anchor else "fresh", influenced=influenced)
        items = snapshot["items"]
        if p2 and self.service.p3 and visible and influenced:
            # A verified failure followed by an unambiguous request for the
            # same value is an execution reminder even if intent extraction
            # would mistake it for a new choice. Never infer an opposite.
            prior = self.work.prior_delivery
            final = prior.get("final", {})
            if self.work.prior_reminder or (
                delivery.NO in final.values()
                and not (
                    prior.get("execution")
                    and final.get("direction") == delivery.UNKNOWN
                )
            ):
                failed_refs = (
                    self.work.refs if self.work.prior_reminder else prior["refs"]
                )
                bound = [
                    row
                    for row in items
                    if failed_refs == {row["id"]: row["revision"]}
                    and _links_to_use(anchor, row, text, items)
                    and delivery.reminder(text, row["value"])
                ]
                if len(bound) == 1:
                    self.work.origin = "execution_reminder"
                    self.work.handled = self.feedback_guard = True
                    self.status = "none"
                    note("attribution", "execution_reminder")
                    return
        if p2 and visible and situations.correction(text):
            # Only a uniquely attributable, version-valid use can be narrowed.
            self.work.handled = True
            self.work.origin = "scope_unverified"
            self.status = "none"
            bound = [r for r in items if _links_to_use(anchor, r, text, items)]
            if len(bound) == 1:
                row = bound[0]
                terms = await situations.exclusions(self.service, previous, text, row)
                if terms and self.connected():
                    narrowed = await store.exclude_context(
                        expected_revision=self.revision,
                        conversation_id=cid,
                        input_id=self.input_id,
                        item_id=row["id"],
                        item_revision=row["revision"],
                        terms=terms,
                        still_connected=self.connected,
                    )
                    if narrowed.committed:
                        self.revision = narrowed["revision"]
                        self.status = "observed"
                        self.work.origin = "scope_corrected"
            note("attribution", self.work.origin)
            return
        restored = False
        if p2 and self.mandate and visible and len(history) >= 4:
            original = await redisplay.source(
                store,
                chats,
                self.work,
                cid,
                _visible(history[:-2]),
                (previous, visible),
                text,
            )
            if original:
                # The original user text may supply labels. The selection
                # remains bound to the latest displayed list and receipt.
                previous = original
                restored = True
        read_only = bool(
            self.mandate
            and (
                self.mandate.reading_only
                or incidental
                or (routing and routing.read_only and not self.reply_to)
                or (
                    p2
                    and self.mandate.decision.delegated
                    and not self.mandate.persistence
                    and not self.mandate.control
                )
            )
        )
        if read_only:
            # Keep the displayed answer and receipt available for a later
            # choice. Merely offering alternatives cannot establish a vote.
            self.status = "none"
            self.feedback_guard = True
            note("mandate", "read_only")
            if not self._allows_match(p2):
                return
        new_goal = read_only or (not visible and not signals.has_intent(text))
        if new_goal and not self._allows_match(p2):
            self.status = "none"
            note("mandate", "no_discretion")
            return
        candidates = (
            [
                row
                for row in items
                if row["source"] == "declared" and row["state"] == "active"
            ]
            if new_goal
            else items
        )
        if (
            p2
            and not new_goal
            and not re.search(r"停|忘|删|关闭|清除|拒绝|别再|不要再", text)
        ):
            candidates = [
                r
                for r in candidates
                if situations.allows_source(r, previous or text)
                or (self.work and r["id"] in self.work.refs)
            ]
        catalog = _catalog(candidates, text + previous)
        note("catalog", "learning", total=len(items), retained=len(catalog))
        p = signals.Proposal()
        if read_only:
            # Only situation matching may read this request. The extractor
            # cannot make a new declaration out of "based on my habits".
            if p2:
                p = signals.Proposal(use=list(range(1, min(2, len(catalog)) + 1)))
        elif catalog or not new_goal:
            analyze = feedback.analyze if p2 else signals.analyze
            p = await analyze(
                self.service.registry,
                self.service.provider,
                self.service.model,
                text,
                previous,
                visible,
                catalog,
                detailed=self.service.detailed_extraction,
            )
        if not self.connected():
            note("turn", "disconnected")
            return
        self.status = "none"
        note("proposal", p.kind, target=p.target)
        if p.kind != "none":
            if self.work:
                self.work.handled = True
                self.work.origin = "unverified_feedback"
            if self.mandate and (
                (
                    p.kind == "declare"
                    and not self.mandate.accepts_declaration(text, p.value)
                )
                or (p.kind in ("choose", "correct") and self.mandate.reading_only)
            ):
                self.feedback_guard = True
                note("mandate", "not_evidence")
                return
            if (
                p2
                and p.kind == "declare"
                and feedback.current_requirement(text, p.value)
            ):
                self.work.origin = "current_requirement"
                note("attribution", self.work.origin)
                return
            if p.target > len(catalog) or not signals.grounded(
                p, text, visible, influenced=influenced
            ):
                note("evidence", "invalid")
                return
            target = catalog[p.target - 1] if p.target else None
            if p.kind in ("stop", "forget"):
                verified = target and (
                    controls.control_target(
                        text, target, items, visible_anchor, kind=p.kind
                    )
                    if self.work
                    else _control_target(text, target, items, anchor)
                )
                if not verified:
                    note("evidence", "unverified_control")
                    return
            if target and target["state"] == "disabled" and p.kind != "forget":
                note("evidence", "stopped")
                return
            if (
                self.work
                and influenced
                and p.kind == "correct"
                and (not target or target["id"] not in self.work.refs)
                and self.work.separate_attribute(
                    target["field"] if target else p.field, text, items
                )
            ):
                influenced = False
                note("attribution", "separate_attribute")
            if (
                influenced
                and p.kind in ("reject", "correct")
                and not _links_to_use(anchor, target, text, items)
            ):
                note("evidence", "unbound_correction")
                return
            value = target["value"] if target and p.same_as_target else p.value
            if restored and (
                p.kind != "choose" or not redisplay.supports(visible, text, value)
            ):
                note("evidence", "inconsistent_redisplay")
                return
            if not self.work and anchor and p.kind in ("choose", "correct", "reject"):
                self.task_id = anchor["task_id"]
            if (
                influenced
                and p.kind == "correct"
                and target
                and value == target["value"]
            ):
                if self.work:
                    self.work.origin = "execution_reminder"
                    note("attribution", "execution_reminder")
                note("evidence", "already_applied")
                return
            scope = target["scope"] if target else p.scope
            attr = target["field"] if target else p.field
            if (
                store.v5
                and not p2
                and p.kind not in ("forget", "stop")
                and any(
                    (r.get("situations") or r.get("exclusions"))
                    and (
                        (scope, attr) == (r["scope"], r["field"])
                        or {"scope": scope, "field": attr} in r.get("aliases", ())
                    )
                    for r in items
                )
            ):
                note("evidence", "context_required")
                return
            source = text if p.kind == "declare" else previous
            if p2 and p.kind in ("choose", "correct", "declare"):
                qualified_scope = situations.period_scope(scope, source)
                if not qualified_scope or not signals.usable_labels(
                    qualified_scope, attr
                ):
                    self.work.origin = "uncertain_condition"
                    note("attribution", "uncertain_condition")
                    return
                if qualified_scope != scope:
                    if influenced or (target and target["id"] in self.work.decisions):
                        self.work.origin = "scope_conflict"
                        note("attribution", "scope_conflict")
                        return
                    target = None
                    scope = qualified_scope
            extra = {}
            if self.work:
                work = self.work
                existing = target
                if p.kind not in ("stop", "forget") and (
                    controls.blocked(scope, attr, items)
                    or (
                        p.scope
                        and p.field
                        and controls.blocked(p.scope, p.field, items)
                    )
                ):
                    work.origin = "control_conflict"
                    note("evidence", "control_conflict")
                    return
                if p.kind in ("choose", "correct"):
                    existing = target or next(
                        (
                            r
                            for r in items
                            if (r["scope"], r["field"]) == (scope, attr)
                            or {"scope": scope, "field": attr} in r.get("aliases", ())
                        ),
                        None,
                    )
                    observation = work.observation(
                        p.kind,
                        existing,
                        value,
                        previous,
                        visible,
                        influenced=influenced,
                    )
                    revising = bool(existing and existing["id"] in work.decisions)
                    if (
                        p2
                        and not observation
                        and p.kind == "correct"
                        and not revising
                        and not influenced
                    ):
                        observation = feedback.observation(
                            previous, visible, text, p.value
                        )
                    if not observation:
                        observation = await work.earlier_instruction(
                            store,
                            chats,
                            value,
                            revising=revising,
                        )
                    if observation:
                        work.origin = observation
                        note("attribution", observation)
                        return
                if p2 and p.kind in ("choose", "correct", "declare"):
                    frame = None
                    if (
                        existing
                        and existing["id"] in work.decisions
                        and p.kind != "declare"
                        and existing.get("situations")
                    ):
                        frame = existing["situations"][-1]
                    if not frame:
                        frame = await situations.learn(
                            self.service, source, scope, attr, value
                        )
                    if not frame or not self.connected():
                        work.origin = "unverified_context"
                        note("attribution", work.origin)
                        return
                    if (
                        self.mandate
                        and self.mandate.persistence
                        and p.kind == "declare"
                    ):
                        from .mandate import declaration_frame

                        cleaned = declaration_frame(source, frame)
                        if cleaned is not frame:
                            note("situation", "effective_from_now")
                            frame = cleaned
                    if existing is None:
                        existing = next(
                            (
                                r
                                for r in items
                                if (r["scope"], r["field"]) == (scope, attr)
                            ),
                            None,
                        )
                    if existing and situations.clashes(existing, frame, source, value):
                        work.origin = "scope_conflict"
                        note("attribution", work.origin)
                        return
                    extra["situation"] = frame
                work.origin = {
                    "choose": "independent",
                    "correct": "correction",
                    "declare": "declared",
                }.get(p.kind, p.kind)
                extra["evidence"] = (
                    work.evidence(visible, p.options, p.selected)
                    if p.kind == "choose"
                    else work.evidence()
                )
                if (
                    isinstance(p, literal_choices.VerifiedChoice)
                    and self.mandate
                    and not restored
                    and (scope, attr) == (p.scope, p.field)
                ):
                    extra["evidence"]["choice_set"] = literal_choices.option_digest(
                        p.options
                    )
                if (
                    target
                    and p.kind in ("choose", "correct", "declare")
                    and (p.scope, p.field) != (scope, attr)
                    and signals.usable_labels(p.scope, p.field)
                ):
                    extra["alias"] = {"scope": p.scope, "field": p.field}
            updated = await store.observe(
                expected_revision=self.revision,
                conversation_id=cid,
                input_id=self.input_id,
                task_id=self.task_id,
                scope=scope,
                field=attr,
                kind=p.kind,
                value=value,
                still_connected=self.connected,
                **extra,
            )
            if getattr(updated, "committed", updated["revision"] != self.revision):
                self.revision = updated["revision"]
                self.event = p.kind
                self.status = "observed"
                if self.work:
                    self.work.register(scope, attr, updated["items"])
                note("evidence", "committed")
            else:
                if self.work:
                    self.work.origin = "no_change"
                note("evidence", "no_change")
            return
        if self.work and (self.work.parent or not self.work.independent):
            # Editing an existing work is not a fresh recommendation request.
            note("eligibility", "continuation")
            return
        if not self._allows_match(p2):
            note("mandate", "no_discretion")
            return
        if incidental and routing:
            text = routing.query
        if not policy.eligible(text):
            note("eligibility", "blocked")
            return
        # Resolve explicit preferences before ever considering a guess.
        for idx in dict.fromkeys(p.use):
            if not 1 <= idx <= len(catalog):
                continue
            row = catalog[idx - 1]
            if re.search(
                r"(?:不要|不想|不能|不选|排除|别用|别选|不考虑|不需要|不喜欢)\s*"
                + re.escape(row["value"]),
                text,
            ):
                continue
            if row["state"] != "active":
                continue
            if row["source"] != "declared":
                continue
            if not p2 and (row.get("exclusions") or row.get("situations")):
                continue
            if self.work and controls.blocked(
                row["scope"], row["field"], items, using=True
            ):
                note("eligibility", "control_conflict")
                continue
            if signals.usable_labels(row["scope"], row["field"]) and signals.safe_label(
                row["value"]
            ):
                self.selected.append(row)
        if p2 and self.selected:
            checked = await situations.predict(self.service, text, self.selected)
            self.selected[:] = self._checked(checked).matches
        if not new_goal and not re.search(
            r"帮我|给我|请写|起草|推荐|整理|挑一|列一", text
        ):
            note("eligibility", "not_new_goal")
        elif (
            len(self.selected) >= 2
            or self.selected
            and not (p2 or self.service.attribute_matching)
        ):
            note("eligibility", "explicit_priority")
        else:
            observing = self.service.shadow_enabled and not snapshot["auto_apply"]
            automatic = snapshot["auto_apply"] or self.service.trial
            explicit = {r["field"] for r in self.selected}
            available = [
                row
                for row in items
                if row["source"] == "inferred"
                and row["strategies"]
                and (p2 or not (row.get("exclusions") or row.get("situations")))
                and not row["auto_paused"]
                and row["field"] not in explicit
                and signals.usable_labels(row["scope"], row["field"])
                and (
                    not self.work
                    or not controls.blocked(
                        row["scope"], row["field"], items, using=True
                    )
                )
            ]
            qualified = [r for r in available if "L2b" in r["strategies"]]
            inferred = _catalog(available if observing else qualified, text)
            note(
                "catalog",
                "matching",
                available=len(available),
                eligible=len(qualified),
                retained=len(inferred),
                invalid_labels=sum(
                    not signals.usable_labels(i["scope"], i["field"]) for i in items
                ),
            )
            if inferred and observing:
                self.service.shadow(self.input_id, text, inferred, self.revision)
            elif inferred and automatic:
                try:
                    if p2:
                        prediction = await situations.predict(
                            self.service,
                            text,
                            inferred,
                            exact=bool(
                                snapshot["auto_apply"]
                                and self.mandate
                                and self.mandate.may_apply
                                and routing
                                and routing.reason == "delegated"
                                and not incidental
                                and not self.selected
                                and self.service.p3
                                and self.service.execution == "e2"
                            ),
                        )
                        if prediction.mode == "error":
                            self.status = "error"
                        prediction = self._checked(prediction)
                    else:
                        prediction = await policy.predict(
                            self.service.registry,
                            self.service.provider,
                            self.service.model,
                            text,
                            inferred,
                            attributes=self.service.attribute_matching,
                        )
                except Exception as exc:
                    if not self.selected:
                        raise
                    note(
                        "match",
                        "timeout" if isinstance(exc, TimeoutError) else "failed",
                    )
                    prediction = policy.Prediction()
                if self.connected():
                    self.selected.extend(
                        prediction.for_rule("L2b")[: 2 - len(self.selected)]
                    )
                    if (
                        self.service.execution in ("guard", "e2")
                        and self.verifies_delivery
                        and self.inferred
                        and len(self.selected) == 1
                    ):
                        self.choice, reason = execution.prepare(
                            text,
                            self.selected[0],
                            ordinary=prediction.mode == "recommend"
                            and prediction.ordinary_use,
                            authorized=bool(self.mandate and self.mandate.may_apply),
                        )
                        note("execution", reason)
                        if reason.startswith("block_"):
                            self.selected.clear()
            else:
                note("eligibility", "no_qualified" if not inferred else "observing")
        if self.selected and self.mandate:
            offered = delivery.delegated_options(text)
            if offered:
                self.selected[:] = [r for r in self.selected if r["value"] in offered]
                if not self.selected:
                    self.choice = None
                    note("mandate", "outside_options")
        if self.selected:
            self.status = "applied"
            note("decision", "applied", fields=len(self.selected))

    async def valid(self) -> bool:
        if (
            self.selected
            and self.mandate
            and not (
                self.mandate.may_apply
                or self.mandate.advice_only
                and self.choice is None
                or (
                    self.mandate.needs_scope
                    and self.service.p2
                    and self.service.store.v5
                    and self.choice is None
                    and all(r["id"] in self.scoped_ids for r in self.selected)
                )
            )
        ):
            return False
        try:
            current = await self.service.store.snapshot()
            return (
                self.connected()
                and current["enabled"]
                and current["revision"] == self.revision
            )
        except PreferenceError:
            return False

    def invalidate(self) -> None:
        self.selected.clear()
        self.choice = None
        self.event = None
        self.status = "stale"
        if self.work:
            self.work.handled = True
            self.work.origin = "stale"
            self.work.independent = False
        note("decision", "stale")

    async def hint(self) -> Message | None:
        if not self.managed:
            return None
        if not await self.valid():
            self.invalidate()
            return None
        if self.event in ("choose", "correct"):
            # Observing a vote should never bias the answer or reveal a score.
            return None
        if self.event:
            content = {
                "declare": "用户这条有明确适用范围的偏好已在本机更新。",
                "forget": "该项偏好已从本机偏好库删除。",
                "stop": "本机已停止学习和使用该项偏好。",
                "reject": "本机已暂停使用该项偏好。",
            }[self.event]
        elif self.mandate and self.mandate.advice_only:
            content = (
                "用户要参考建议，最终由用户决定。以下是本轮可参考的倾向，"
                "不得视为用户已经决定、长期承诺或执行授权。"
                + "；".join(
                    f"{row['scope']} / {row['field']} = {row['value']}"
                    for row in self.selected
                )
            )
        elif self.inferred:
            explicit = [r for r in self.selected if r["source"] == "declared"]
            content = (
                "以下是从以往选择或纠正推测的习惯，用户未明确设定。"
                "仅用于本次尚未确定且适用的取舍或排版："
                + "；".join(
                    f"{row['scope']} / {row['field']} = {row['value']}"
                    for row in self.selected
                    if row["source"] == "inferred"
                )
                + "。直接给出符合当前任务的结果。有足够条件时直接选择。"
                "不要解释或复述这条推测，不声称用户说过或设置过。"
                "不得据此杜撰日程、事实或选择理由。"
            )
            if explicit:
                content += "用户明确的偏好优先：" + "；".join(
                    f"{r['scope']} / {r['field']} = {r['value']}" for r in explicit
                )
        else:
            content = (
                "本次建议或草稿请按以下适用偏好处理相关属性："
                + "；".join(
                    f"{row['scope']} / {row['field']} = {row['value']}"
                    for row in self.selected
                )
                + "。同时满足其中的取舍和省略要求。"
            )
        note("answer", "hint_prepared", fields=len(self.selected))
        return Message(
            name="taskmind_preference",
            role=MessageRole.USER,
            content=content + " 以当前要求和可行条件为准。不得据此执行操作、获取权限"
            "或重复写入记忆。无需复述偏好。",
        )

    def receipt(self, result: AgentResult, run_id: str) -> dict | None:
        if not self.record:
            return None
        eligible = (
            result.learnable
            and not result.tool_calls
            and bool(result.content)
            and not signals.private_or_unsafe(result.content or "")
        )
        if eligible:
            self.result_id = run_id
        refs = {row["id"]: row["revision"] for row in self.selected if eligible}
        extra = {}
        if self.work:
            delivered = self.work.attempts[-1]["refs"] if self.work.attempts else {}
            refs = {k: v for k, v in refs.items() if delivered.get(k) == v}
            self.work.refs.update(refs)
            try:
                data = self.work.finish(
                    run_id, eligible, bool(result.content and result.ok)
                )
                if eligible and self.source_request:
                    data["binding"] = redisplay.digest(
                        self.conversation_id, self.source_request, result.content or ""
                    )
                extra["lineage"] = self.service.store.seal_lineage(data)
            except PreferenceError:
                note("lineage", "unavailable")
                self.result_id = None
                return None
        note("answer", "visible" if eligible else "unavailable", used=len(refs))
        return dict(
            owner=self.service.store.partition,
            input_id=self.input_id,
            result_id=run_id,
            task_id=self.task_id,
            influenced=int(bool(refs) if self.work else bool(self.selected)),
            visible=int(eligible),
            usage_refs=json.dumps(refs, separators=(",", ":")) if refs else None,
            **extra,
        )


_active: ContextVar[PreferenceTurn | None] = ContextVar("preference_turn", default=None)


@contextmanager
def preference_request(turn: PreferenceTurn) -> Iterator[None]:
    token = _active.set(turn)
    try:
        yield
    finally:
        _active.reset(token)


def current_turn(conversation_id: str | None) -> PreferenceTurn | None:
    turn = _active.get()
    return turn if turn and turn.conversation_id == conversation_id else None
