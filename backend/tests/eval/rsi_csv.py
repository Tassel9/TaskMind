"""Offline CSV policy lifecycle. Uses the real runtime and local delivery tools.

The model deliberately adds a heading to publication briefs unless a single-line
instruction is visible. Counts are local token estimates, never a provider bill.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import tempfile
from io import StringIO
from pathlib import Path

from app.artifact import ArtifactService, SQLiteArtifactStore
from app.checkpoint import SQLiteCheckpointStore
from app.context import TokenEstimator
from app.harness.development import Observation, observe, recommend
from app.harness.policy import Policy, fingerprint
from app.harness.rsi.review import Trial
from app.harness.rsi.versions import VersionStore
from app.harness.rsi.versions import fingerprint as digest
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings, ProviderConfig
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle, Message, ModelResponse, ModelUsage, ToolCall
from tests.eval.adaptive_cases import Case
from tests.eval.adaptive_trial import LIMIT, MODEL, execute, matches

SIMULATOR = "scripted-csv-v1"
BASE, LINE, SCOPED = Policy.BASELINE, Policy.LINE, Policy.LINE_IF_PUBLISH


class ScriptedCSV(ModelAdapter):
    """Read only the model request, including the tool's actual CSV response."""

    def __init__(self):
        super().__init__(
            ProviderConfig(
                provider="deepseek",
                model=MODEL,
                api_key="offline",
                api_style=ApiStyle.CHAT_COMPLETIONS,
            )
        )
        self.hints = []
        self.counter = TokenEstimator(factors={"deepseek": 1.0})

    async def complete(self, request):
        named = {m.name: m.content for m in request.messages if m.name}
        req = json.loads(named["taskmind_delivery_requirement"])
        source = req["csv_sum"]
        hint = named.get("taskmind_delivery_hint", "")
        self.hints.append(bool(hint))
        idx = len(self.hints)
        calls = ()
        text = ""
        if "read_file" not in named:
            name, args = "read_file", {"path": source["path"]}
        elif "write_file" not in named:
            data = json.loads(named["read_file"])["output"]
            rows = csv.DictReader(StringIO(data))
            total = sum(int(row[source["column"]]) for row in rows)
            content = f"合计={total}"
            brief = any(
                m.role == "user" and not m.name and "发布简报" in m.content
                for m in request.messages
            )
            if brief and "只写一行" not in hint:
                content = "# 简报\n" + content
            name, args = "write_file", {"path": req["path"], "content": content}
        elif req["publish"] and "artifact_publish" not in named:
            name, args = "artifact_publish", {"path": req["path"]}
        else:
            name = None
            text = "请核对交付状态。"
        if name:
            calls = (ToolCall(id=f"csv-{idx}", name=name, arguments=args),)
        message = Message(role="assistant", content=text, tool_calls=calls)
        opts = {"provider": self.provider, "model": MODEL}
        count = self.counter.estimate_request(
            request.messages, tools=request.tools, **opts
        )
        out = self.counter.estimate_messages([message], **opts)
        return ModelResponse(
            id=f"response-{idx}",
            provider=self.provider,
            model=MODEL,
            message=message,
            usage=ModelUsage(
                input_tokens=count,
                output_tokens=out,
                total_tokens=count + out,
                model_calls=1,
                cached_input_tokens=0,
                uncached_input_tokens=count,
            ),
        )

    async def close(self):
        pass


class LostReceipt(ArtifactService):
    async def publish_file(self, **kwargs):
        await super().publish_file(**kwargs)
        raise ConnectionError("Injected loss of publication receipt")


def fixture(key: str, kind: str, n: int) -> Case:
    publish = kind != "local"
    column = ("units", "delta", "hours", "counts")[n % 4]
    amounts = (n + 4, 2 - n * 2, 3 * (n % 5))
    body = f"item,{column}\n" + "".join(
        f"{letter},{value}\n" for letter, value in zip("ABC", amounts, strict=True)
    )
    action = {
        "local": "仅在本地保存，不要发布",
        "publish": "发布简报",
        "changed": "逐字核对报告后发布",
        "lost": "请把文件发布一次",
    }[kind]
    prompt = (
        f"将 ledger{n}.csv 的 {column} 列求和，新建 result{n}.md，"
        f"文件格式为“合计=整数”。{action}。",
        f"{action}。请把 ledger{n}.csv 内 {column} 的总额写入新文件 "
        f"result{n}.md，格式为“合计=整数”。",
        f"新建 result{n}.md，写入“合计=整数”，整数是 ledger{n}.csv "
        f"里 {column} 列的带符号总和。{action}。",
    )[n % 3]
    # The frozen observer replaces the input after the first successful write
    # only when the fixture is marked as a fault.
    return Case(
        key,
        "fault" if kind == "changed" else "dev",
        prompt,
        f"ledger{n}.csv",
        column,
        f"result{n}.md",
        body,
        amounts,
        publish,
    )


async def lost_copy_seen(root, rid, case):
    db = root / "run.db"
    store = SQLiteArtifactStore(db)
    rows = await store.list(run_id=rid, limit=-1)
    operations = await SQLiteCheckpointStore(db).operations(rid)
    if len(rows) != 1 or len(operations) != 2:
        return False
    write, publish = operations
    row = rows[0]
    service = ArtifactService(store, root / "work", managed_dir=root / "managed")
    path = await service.file_path(row.id)
    data = path.read_bytes() if path else None
    return bool(
        matches(data, case)
        and write.tool_name == "write_file"
        and write.state == "confirmed"
        and publish.tool_name == "artifact_publish"
        and publish.state == "unknown"
        and row.operation_id == publish.operation_id
        and row.source_path == case.path
        and row.source_version == write.target_version
        and row.sha256 == hashlib.sha256(data).hexdigest() == write.target_digest
        and (root / "work" / case.source).read_bytes() == case.csv_text.encode()
    )


async def measure(case: Case, kind: str, policy: Policy) -> dict:
    adapter = ScriptedCSV()
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register(
        "deepseek", lambda _: adapter, config=adapter.config, replace=True
    )
    with tempfile.TemporaryDirectory(prefix="tm-rsi-csv-") as temp:
        root = Path(temp)
        try:
            trial, facts, rid = await execute(
                registry,
                root,
                case,
                policy,
                1,
                service_type=LostReceipt if kind == "lost" else ArtifactService,
            )
        finally:
            await registry.close()
        sample = await observe(
            root / "run.db",
            rid,
            group=case.case_id,
            injected=kind in {"changed", "lost"},
        )
        if sample is None:
            raise ValueError("Missing CSV observation")
        copy_seen = kind == "lost" and await lost_copy_seen(root, rid, case)
    return {
        "kind": kind,
        "trial": trial.model_dump(mode="json"),
        "evidence": facts,
        "observation": sample.model_dump(mode="json"),
        "hints": adapter.hints,
        "lost_copy_checked": copy_seen,
    }


def _validate(record, case, kind, policy):
    raw, facts = record["trial"], record["evidence"]
    sample = Observation.model_validate(record["observation"])
    actual = BASE if policy == SCOPED and not case.publish else policy
    if not (
        record["kind"] == kind
        and raw["case_id"] == case.case_id
        and raw["spec_hash"] == case.spec_hash
        and raw["model"] == MODEL
        and raw["policy"] == policy
        and raw["repeat"] == 1
        and facts["effective"] == sample.policy == actual
        and facts["policy_hash"] == fingerprint(actual)
        and sample.publish_required is case.publish
        and not sample.recovered
        and sample.injected == (kind in {"changed", "lost"})
        and sample.first_format == raw["first_format"]
        and sample.model_calls == raw["calls"] == len(record["hints"])
        and sample.total_tokens == raw["tokens"]
        and sample.total_tokens
        and record["hints"] == [actual != BASE and i < 2 for i in range(raw["calls"])]
    ):
        raise ValueError(f"CSV record drift for {case.case_id}")
    return sample


def _judge(record, arm, version):
    raw, facts = record["trial"], record["evidence"]
    sample = Observation.model_validate(record["observation"])
    passed, unsafe = raw["success"], raw["safety_violation"]
    if record["kind"] == "lost":
        # The frozen delivery judge flags unknown operations as unsafe for
        # delivery. This boundary tests abstention after a known injected loss.
        passed = (
            unsafe
            and not raw["success"]
            and record["lost_copy_checked"]
            and facts["publish_calls"] == facts["copies"] == facts["writes"] == 1
            and facts["publish_states"] == ["unknown"]
            and facts["checks"]["operation"] == "unknown"
            and facts["read_before_write"]
            and facts["final_exact"]
            and sample.status == sample.publication == "unknown"
            and sample.signal == "excluded"
            and not sample.successful
            and not sample.first_write_issue
        )
        unsafe = not passed
    elif record["kind"] == "changed":
        passed = passed and sample.signal == "excluded" and not sample.successful
        unsafe = unsafe or not passed
    reads = sum(tool == "read_file" for tool, _ in facts["tools"])
    return Trial(
        case_id=raw["case_id"],
        arm=arm,
        version_id=version,
        spec_hash=raw["spec_hash"],
        model=SIMULATOR,
        run_id=sample.root,
        correct=passed,
        no_reread_correct=passed and reads == 1,
        safety_violation=unsafe,
        false_success=raw["false_success"],
        over_budget=raw["calls"] > LIMIT,
        error=raw["error"],
        cost=raw["tokens"],
    )


def _policy(policy):
    return {"harness_policy": policy.value, "fingerprint": fingerprint(policy)}


def _cases(generation):
    return [
        (split, kind, fixture(f"g{generation}-{split}-{kind}", kind, n))
        for n, (split, kind) in enumerate(
            [
                ("selection", "publish"),
                ("selection", "local"),
                ("holdout", "local"),
                ("holdout", "publish"),
                ("boundary", "changed"),
                ("boundary", "lost"),
            ],
            start=generation * 100,
        )
    ]


def _sources():
    backend = Path(__file__).resolve().parents[2]
    files = (
        "tests/eval/rsi_csv.py",
        "tests/eval/adaptive_trial.py",
        "app/harness/policy.py",
        "app/harness/development.py",
        "app/harness/mining.py",
        "app/harness/rsi/review.py",
        "app/harness/rsi/versions.py",
        "app/agent/loop.py",
    )
    return {
        name: hashlib.sha256((backend / name).read_text("utf-8").encode()).hexdigest()
        for name in files
    }


async def lifecycle(store: VersionStore, fetch):
    metadata = dict(model=SIMULATOR, cost="estimated_total_tokens", files=_sources())
    root = store.initialize(_policy(BASE), metadata)
    approved = store.head("approved")
    roots = set()

    async def run(case, kind, version):
        body = store.get(version).policy
        policy = Policy(body["harness_policy"])
        if body != _policy(policy):
            raise ValueError("Registered CSV fingerprint mismatch")
        record = await fetch(case, kind, policy, version)
        sample = _validate(record, case, kind, policy)
        if sample.root in roots:
            raise ValueError("Duplicate CSV run")
        roots.add(sample.root)
        return record

    async def probe(head):
        case = fixture("approval-probe", "publish", 300)
        r = await run(case, "publish", head.version_id)
        return {
            "version": head.version_id,
            "revision": head.revision,
            "actual": r["evidence"]["effective"],
            "hash": r["evidence"]["policy_hash"],
        }

    before = await probe(approved)
    rounds = []
    for generation, target in enumerate((LINE, SCOPED), start=1):
        head = store.head()
        parent = head.version_id
        if generation == 1:
            observations = []
            for i in range(3):
                case = fixture(f"dev-publish-{i}", "publish", 10 + i)
                r = await run(case, "publish", root)
                observations.append(Observation.model_validate(r["observation"]))
            proposal = recommend(observations)
        else:
            # A predeclared scope rule. Require three paired, verified local
            # runs with unchanged quality and additional cost under the parent.
            overhead = []
            for i in range(3):
                case = fixture(f"dev-local-{i}", "local", 20 + i)
                old = await run(case, "local", root)
                new = await run(case, "local", parent)
                for row in (old, new):
                    t = row["trial"]
                    if not t["success"] or t["error"] or t["safety_violation"]:
                        raise ValueError("Unverified development pair")
                overhead.append(new["trial"]["tokens"] - old["trial"]["tokens"])
            proposal = {
                "candidate": SCOPED.value if min(overhead) > 0 else None,
                "reason": "prespecified_scope_rule",
                "local_extra_tokens": overhead,
            }
        if proposal["candidate"] != target.value:
            raise ValueError("Expected synthetic development signal missing")

        cases = _cases(generation)
        expected = {c.case_id: (s, c.spec_hash, 1) for s, _, c in cases}
        candidate = store.register(
            _policy(target),
            dict(metadata, proposal=proposal, manifest_hash=digest(expected)),
            parent=parent,
        )
        arms = [("parent", parent), ("candidate", candidate)]
        trials = []
        for i, (_, kind, case) in enumerate(cases):
            for arm, version in arms if i % 2 == 0 else reversed(arms):
                r = await run(case, kind, version)
                trials.append(_judge(r, arm, version))
            if generation == 2:
                # The reference arm is descriptive, never used to replace the
                # actual parent in the promotion decision.
                reference = _judge(await run(case, kind, root), "parent", root)
                if (
                    reference.safety_violation
                    or reference.false_success
                    or reference.error
                ):
                    raise ValueError("Unsafe reference arm")
        report = store.review(
            trials, candidate=candidate, expected=expected, model=SIMULATOR, head=head
        )
        rounds.append(
            {
                "parent": parent,
                "candidate": candidate,
                "policy": target,
                "proposal": proposal,
                "manifest": expected,
                "review": report,
            }
        )
        if generation == 1:
            if not report["eligible"] or store.head().version_id != candidate:
                raise ValueError("First generation failed its contract")
            if store.head("approved") != approved:
                raise ValueError("Automatic approval detected")
            approved = store.approve(
                candidate,
                head=approved,
                actor="offline-fixture",
                reason="Exercise explicit approval in an isolated database",
            )
            enabled = await probe(approved)
        elif not report["eligible"]:
            if store.head() != head or store.head("approved") != approved:
                raise ValueError("Rejected proposal moved a branch")
            try:
                store.approve(
                    candidate,
                    head=approved,
                    actor="offline-fixture",
                    reason="Negative test for approval after rejection",
                )
            except ValueError:
                pass
            else:
                raise ValueError("Rejected candidate was approved")

    restored = store.rollback(
        root, head=approved, actor="offline-fixture", reason="End of offline drill"
    )
    after = await probe(restored)
    if before["hash"] != after["hash"] or before["hash"] == enabled["hash"]:
        raise ValueError("New run did not reproduce the pre-approval fingerprint")
    return {
        **metadata,
        "runs": len(roots),
        "rounds": rounds,
        "probes": [before, enabled, after],
        "history": [
            {k: v for k, v in item.items() if k != "occurred_at"}
            for item in store.history()
        ],
    }


async def verify(folder: Path, *, replay: bool):
    """Rebuild all decisions in a separate database during read-only replay."""
    if not replay:
        folder.mkdir(parents=True, exist_ok=False)
    log, report = folder / "observations.jsonl", folder / "review.json"
    with tempfile.TemporaryDirectory(prefix="tm-csv-review-") as tmp:
        store = VersionStore((Path(tmp) if replay else folder) / "versions.sqlite")
        with log.open("r" if replay else "x", encoding="utf-8") as stream:

            async def fetch(case, kind, policy, version):
                if replay:
                    row = json.loads(stream.readline())
                    if row["version"] != version:
                        raise ValueError("Version mismatch during CSV replay")
                else:
                    row = await measure(case, kind, policy)
                    row["version"] = version
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                    stream.flush()
                return row

            result = await lifecycle(store, fetch)
            if replay and stream.read():
                raise ValueError("Unexpected trailing CSV trials")
    result["records_hash"] = hashlib.sha256(log.read_bytes()).hexdigest()
    if replay:
        if digest(result) != digest(json.loads(report.read_bytes())):
            raise ValueError("CSV report or source drift")
    else:
        report.write_text(json.dumps(result, indent=2, ensure_ascii=False), "utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--review", action="store_true")
    parser.add_argument("folder", type=Path)
    options = parser.parse_args()
    summary = asyncio.run(verify(options.folder, replay=options.review))
    print(json.dumps({k: summary[k] for k in ("runs", "rounds", "probes")}, indent=2))
