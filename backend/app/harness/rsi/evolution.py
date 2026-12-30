"""Host-controlled iteration. Proposers supply data, never evaluator or loader code."""

from collections.abc import Sequence
from dataclasses import dataclass

from .optimizer import Change, Retention
from .review import Manifest, Trial, evaluate
from .versions import Head, VersionStore, fingerprint


@dataclass(frozen=True)
class Candidate:
    version_id: str
    policy: Retention


class Evolution:
    """One isolated search. Production activation is a separate, explicit decision."""

    def __init__(
        self,
        store: VersionStore,
        *,
        model: str,
        implementation: str,
        selection: Manifest,
        sealed: Manifest,
        initial: Retention,
    ):
        self.store = store
        self.selection = dict(selection)
        self.sealed = dict(sealed)
        if self.selection.keys() & self.sealed.keys() or {
            x[1] for x in selection.values()
        } & {x[1] for x in sealed.values()}:
            raise ValueError("contaminated holdout")
        self.model = model
        self.identity = dict(
            model=model,
            implementation=implementation,
            manifest_hash=fingerprint(selection),
            final_manifest_hash=fingerprint(sealed),
        )
        self.root = store.initialize(initial.model_dump(), self.identity)

    def read(self, version_id: str) -> Retention:
        version = self.store.get(version_id)
        if any(version.metadata.get(k) != v for k, v in self.identity.items()):
            raise ValueError("experiment drift")
        return Retention.model_validate(version.policy)

    def prepare(
        self,
        *,
        head: Head,
        proposer: str,
        changes: Sequence[Change],
        evidence_hash: str,
        prompt_hash: str,
    ) -> list[Candidate]:
        if self.store.head(head.branch) != head or head.branch == "approved":
            raise ValueError("invalid experimental head")
        parent = self.read(head.version_id)
        self.read(proposer)
        if proposer not in (self.root, head.version_id) or len(changes) > 2:
            raise ValueError("invalid proposer or candidate count")
        candidates = []
        for change in changes:
            item = Change.model_validate_json(change.model_dump_json())
            policy = item.apply(parent)
            if any(c.policy == policy for c in candidates):
                raise ValueError("duplicate candidate")
            metadata = dict(
                **self.identity,
                branch=head.branch,
                proposer_version=proposer,
                proposal=item.model_dump(mode="json"),
                evidence_hash=evidence_hash,
                prompt_hash=prompt_hash,
            )
            vid = self.store.register(
                policy.model_dump(), metadata, parent=head.version_id
            )
            candidates.append(Candidate(vid, policy))
        return candidates

    def select(self, head: Head, competitors: dict[str, list[Trial]]) -> dict:
        """All admissible competitors face the same parent and same cases."""
        if (
            self.store.head(head.branch) != head
            or head.branch == "approved"
            or len(competitors) > 2
        ):
            raise ValueError("invalid branch")
        reports = {}
        scores = {}
        reference = None
        for key, trials in competitors.items():
            v = self.store.get(key)
            if v.parent != head.version_id or v.metadata.get("branch") != head.branch:
                raise ValueError("branch or parent mismatch")
            self.read(key)
            current = fingerprint(
                sorted(
                    [r.model_dump() for r in trials if r.arm == "parent"],
                    key=lambda r: (r["case_id"], r["repeat"]),
                )
            )
            if reference is not None and current != reference:
                raise ValueError("unequal parent receipts")
            reference = current
            report = evaluate(
                trials,
                parent=head.version_id,
                candidate=key,
                model=self.model,
                expected=self.selection,
            )
            reports[key] = report
            if report["eligible"]:
                metrics = report["groups"]["selection"]["candidate"]
                scores[key] = (
                    -metrics["correct"],
                    -metrics["no_reread_correct"],
                    metrics["cost"],
                    key,
                )
        winner = min(scores, key=scores.get) if scores else None
        # Persist rejected reviews before the sole possible branch advance.
        for vid, report in reports.items():
            if report["eligible"] and vid != winner:
                continue
            if vid == winner:
                continue
            decision = self.store.review(
                competitors[vid],
                candidate=vid,
                model=self.model,
                expected=self.selection,
                head=head,
                branch=head.branch,
            )
            if decision != report:
                raise ValueError("selection review drift")
        if winner:
            final = self.store.review(
                competitors[winner],
                candidate=winner,
                model=self.model,
                expected=self.selection,
                head=head,
                branch=head.branch,
            )
            if final != reports[winner]:
                raise ValueError("winner review drift")
        return {
            "reports": reports,
            "chosen": winner or head.version_id,
            "advanced": bool(winner),
            "parent": head.version_id,
        }
