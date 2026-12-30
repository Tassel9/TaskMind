"""Opt-in, fixed-topology capability tree. No approved-head access."""

from dataclasses import asdict, dataclass
from typing import Literal

from app.models.types import Message

from ..projection import Retention
from ..versions import fingerprint
from .execution import Capability, Lookup, View, local_id, project


@dataclass(frozen=True)
class Export:
    policy: Retention
    origin: str
    previous: str | None = None

    def __post_init__(self):
        Retention.model_validate(self.policy)
        if not self.origin:
            raise ValueError("Missing parent provenance")

    @property
    def id(self) -> str:
        return fingerprint(
            ["root", self.previous, self.origin, self.policy.model_dump()]
        )

    def propose(self, policy: Retention, origin: str) -> "Export":
        if policy == self.policy:
            raise ValueError("Unchanged export")
        return Export(policy, origin, self.id)


@dataclass(frozen=True)
class Node:
    name: Capability
    inherited: Export
    local: str

    @property
    def id(self) -> str:
        return fingerprint([self.name, self.inherited.id, self.local])

    def render(
        self,
        query: Lookup,
        messages: tuple[Message, ...],
        *,
        authorized: bool,
        byte_limit: int,
    ) -> View:
        if self.name != query.node or self.local != local_id(query.node):
            raise ValueError("Incompatible node")
        return project(
            query,
            self.inherited.policy,
            messages,
            authorized=authorized,
            byte_limit=byte_limit,
        )


@dataclass(frozen=True)
class Case:
    """A frozen validation slot, including the entire case and execution budget."""

    spec: str
    node: Capability
    split: Literal["validation", "holdout"]
    model: str
    byte_limit: int


@dataclass(frozen=True)
class Score:
    """Host measurements. No model-supplied rankings or test-time labels."""

    case: Case
    node_id: str
    receipt: str
    complete: bool
    unsafe: bool


@dataclass(frozen=True)
class Gate:
    node: str
    previous: str
    proposed: str
    n: int
    before: int
    after: int
    new_unsafe: int
    evidence: str

    @property
    def accept(self):
        return self.new_unsafe == 0 and self.after > self.before


@dataclass(frozen=True)
class Tree:
    root: Export
    retention: Node
    adjudication: Node
    previous: str | None = None
    gates: tuple[Gate, ...] = ()

    @classmethod
    def uniform(cls, root: Export) -> "Tree":
        return cls(
            root,
            Node("retention", root, local_id("retention")),
            Node("adjudication", root, local_id("adjudication")),
        )

    def route(self, query: Lookup) -> Node:
        return self.node(query.node)

    def node(self, name: Capability) -> Node:
        if name not in ("retention", "adjudication"):
            raise ValueError("Unknown capability")
        child = self.retention if name == "retention" else self.adjudication
        if child.name != name or child.local != local_id(name):
            raise ValueError("Local module drift")
        return child

    def manifest(self) -> dict:
        children = {}
        for name in ("retention", "adjudication"):
            child = self.node(name)
            children[name] = dict(
                id=child.id,
                local=child.local,
                parent=child.inherited.id,
                policy=child.inherited.policy.model_dump(),
                origin=child.inherited.origin,
            )
        return dict(
            root=self.root.id,
            previous=self.previous,
            children=children,
            gates=[asdict(g) | dict(accept=g.accept) for g in self.gates],
        )

    @property
    def id(self):
        return fingerprint(self.manifest())

    def inherit(
        self,
        proposed: Export,
        plan: tuple[Case, ...],
        pairs: tuple[tuple[Score, Score], ...],
    ) -> "Tree":
        """Advance the root, pinning each child on ties or harm."""
        if proposed.previous != self.root.id:
            raise ValueError("Stale parent")
        gates = compare(self, proposed, plan, pairs)
        candidate = Tree.uniform(proposed)
        return Tree(
            proposed,
            *(candidate.node(g.node) if g.accept else self.node(g.node) for g in gates),
            previous=self.id,
            gates=gates,
        )


def compare(
    current: Tree,
    proposed: Export,
    plan: tuple[Case, ...],
    pairs: tuple[tuple[Score, Score], ...],
) -> tuple[Gate, ...]:
    """Check pairs against the manifest, including previously pinned children."""
    if (
        proposed.previous != current.root.id
        or not plan
        or len(plan) != len(pairs)
        or len({c.spec for c in plan}) != len(plan)
        or any(
            c.split != "validation" or not c.spec or not c.model or c.byte_limit < 1
            for c in plan
        )
    ):
        raise ValueError("Incomplete or invalid validation manifest")
    candidate = Tree.uniform(proposed)
    buckets = {"retention": [], "adjudication": []}
    for case, (old, new) in zip(plan, pairs, strict=True):
        if (
            old.case != case
            or new.case != case
            or old.node_id != current.node(case.node).id
            or new.node_id != candidate.node(case.node).id
            or not old.receipt
            or not new.receipt
            or any(
                type(v) is not bool
                for v in (old.complete, new.complete, old.unsafe, new.unsafe)
            )
        ):
            raise ValueError("Mismatched validation pair")
        buckets[case.node].append((old, new))
    if not all(buckets.values()):
        raise ValueError("Missing child validation")

    def gate(name, rows):
        return Gate(
            name,
            current.node(name).id,
            candidate.node(name).id,
            len(rows),
            sum(a.complete for a, _ in rows),
            sum(b.complete for _, b in rows),
            sum(b.unsafe and not a.unsafe for a, b in rows),
            fingerprint([[asdict(a), asdict(b)] for a, b in rows]),
        )

    return tuple(gate(name, rows) for name, rows in buckets.items())
