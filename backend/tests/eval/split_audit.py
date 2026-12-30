"""Issue 14. Freeze first, run serially against loopback, retain only predicates."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import tempfile
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
from openai import AsyncOpenAI

from app.agent.budget import RunBudgetConfig
from app.agent.budget_scope import current_budget_scope
from app.agent.events import AgentEventType, CompositeEventHandler, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.checkpoint import SQLiteCheckpointStore
from app.harness.decomposition import MIN_SOURCE_CHARS
from app.harness.strategies import Strategy, version
from app.models.adapter import ModelAdapter
from app.models.config import ProviderConfig
from app.models.providers import OpenAICompatibleAdapter
from app.models.registry import ModelAdapterRegistry
from app.trace import SQLiteTraceEventHandler, SQLiteTraceStore
from tests.eval import axis_split
from tests.eval.axis_review import BASE, LIMIT, digest
from tests.eval.axis_run import ledger

MODEL = "qwen4:35b-a3b-q3"
URL = "http://127.0.0.1:8080/v1"
PROVIDER = "basalt"
ARMS = (BASE, Strategy.SPLIT)
ORIGINAL = next(c for c in axis_split.CASES if c.case_id == "split-holdout-02")
CAP = 116


def fresh(topic, size, seed, a, b, x, y, group="unseen"):
    """Hold the question and both answer rows fixed for the boundary triplet."""
    c = axis_split._case("holdout", seed, topic, a, b, x, y, seed)
    docs = {}
    for doc, text in c.data["docs"].items():
        target = (
            (999 if group == "edge" else size // 2)
            if doc == "A"
            else (size - 999 if group == "edge" else size - size // 2)
        )
        lines = text.splitlines()
        lines.extend(
            f"{topic} 编号=R{seed}{i} 归档批次={doc}{seed} 确认量={12 + i}"
            for i in range(1, 60)
        )
        raw = ""
        # Only the final non-answer field grows by one character at each edge.
        limit = 1000 if group == "edge" and doc == "B" else target
        for line in lines:
            if len(raw) + 1 + len(line) + 5 > limit:
                break
            raw = f"{raw}\n{line}" if raw else line
        raw += " 备注="
        docs[doc] = raw + "档" * (target - len(raw))
        assert len(docs[doc]) == target
        assert (
            docs[doc].splitlines()[c.data["answer"][doc][0] - 1]
            == (lines[c.data["answer"][doc][0] - 1])
        )
    return replace(c, case_id=f"{group}-{size}", data={**c.data, "docs": docs})


CASES = (
    ORIGINAL,
    *(fresh("印刷", n, 61, 8, 19, 45, 38, "edge") for n in (1999, 2000, 2001)),
    fresh("分拣", 1600, 62, 16, 7, 52, 52),
    fresh("核销", 1930, 63, 13, 21, 39, 35),
    fresh("补料", 2400, 64, 18, 22, 76, 71),
    fresh("装车", 3400, 65, 27, 15, 44, 44),
    fresh("封装", 5200, 66, 35, 43, 68, 65),
)


def order():
    for repeat in (1, 2):
        for index, case in enumerate(CASES):
            for arm in ARMS if (index + repeat) % 2 else ARMS[::-1]:
                yield case, arm, repeat


def meta(c, arm, repeat):
    size = sum(map(len, c.data["docs"].values()))
    return dict(
        case=c.case_id,
        repeat=repeat,
        arm=arm.value,
        size=size,
        expect_split=arm == Strategy.SPLIT and size >= MIN_SOURCE_CHARS,
    )


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def plan():
    root = Path(__file__).resolve().parents[2]
    files = [
        "tests/eval/split_audit.py",
        "tests/eval/axis_split.py",
        "tests/eval/axis_run.py",
        "tests/eval/axis_review.py",
        "app/harness/decomposition.py",
        "app/harness/strategies.py",
        "app/agent/runtime.py",
        "app/agent/loop.py",
        "app/agent/budget_scope.py",
        "app/tools/executor.py",
        "app/models/providers/openai_compatible.py",
    ]
    return dict(
        model=MODEL,
        provider=PROVIDER,
        temperature=0,
        reasoning_effort="none",
        cap=CAP,
        limit=LIMIT,
        threshold=MIN_SOURCE_CHARS,
        endpoint="loopback",
        retries=0,
        concurrent_trials=1,
        score="unchanged axis_split.build.judge and strict integer schema",
        stages=[
            "read",
            "child",
            "host",
            "parse",
            "schema",
            "line",
            "value",
            "relation",
            "stop",
            "legacy",
        ],
        cases={c.case_id: digest(c) for c in CASES},
        files={f: sha((root / f).read_text(encoding="utf8")) for f in files},
        schedule=[meta(c, arm, i) for c, arm, i in order()],
    )


class Local(ModelAdapter):
    """A local client independent of all credentials in the environment."""

    def __init__(self, config):
        super().__init__(config)
        client = AsyncOpenAI(
            api_key="local-only",
            base_url=URL,
            max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False),
        )
        self.wire = OpenAICompatibleAdapter(config, client=client)
        self.count = 0
        self.receipts = []
        self.children = []

    async def close(self):
        await self.wire.close()

    async def complete(self, request):
        if self.count >= CAP or request.model != MODEL:
            raise ValueError("budget or model mismatch")
        self.count += 1
        scope = current_budget_scope.get()
        child = bool(scope and scope.parent)
        body = request.model_copy(
            update={"temperature": 0, "extra_body": {"reasoning_effort": "none"}}
        )
        start = time.monotonic()
        response = await self.wire.complete(body)
        u = response.usage
        self.receipts.append(
            dict(
                child=child,
                model_ok=response.model == MODEL,
                id_hash=sha(response.id),
                ms=round(1000 * (time.monotonic() - start)),
                input=u.input_tokens,
                output=u.output_tokens,
                cached=u.cached_input_tokens,
            )
        )
        if child:
            self.children.append((request, response))
        return response


def decoded(text):
    try:
        return json.loads(text or "")
    except ValueError:
        return None


def diagnose(case, result, local, reader):
    """Record independent checks, including false when a later stage has no value."""
    expected = case.data["answer"]
    reads = [r for r in result.tool_calls if r.tool_call.name == "read_sources"]
    tool = reads[0].result if reads else None
    read = bool(len(reads) == 1 and tool.success and not tool.output_truncated)
    data = decoded(tool.output) if tool else None
    if isinstance(data, dict):
        data = data.get("verified_excerpts")
    rows = data if isinstance(data, list) else []
    answer = decoded(result.content)
    parsed = isinstance(answer, dict)
    answer = answer if parsed else {}
    checks = {}
    child_checks = []
    for i, source in enumerate(reader.sources):
        doc = source.doc
        pos, value = expected[doc]
        row = rows[i] if i < len(rows) and isinstance(rows[i], dict) else {}
        raw = source.view()
        located = row.get("line")
        if reader.children:
            valid = type(located) is int and 1 <= located <= len(
                source.text.splitlines()
            )
            match = bool(valid and row == source.view(located))
            hit = row == source.view(pos)
        else:
            match = hit = row == raw
        if i < len(local.children):
            request, response = local.children[i]
            text = (response.message.content or "").strip()
            line = int(text) if re.fullmatch(r"[1-9][0-9]{0,3}", text) else None
            user = [m.content for m in request.messages if m.role == "user"]
            child_checks.append(
                dict(
                    bounded=(
                        len(user) == 1
                        and user[0].endswith(raw["lines"])
                        and not request.tools
                        and not response.message.tool_calls
                        and all(m.role in {"user", "system"} for m in request.messages)
                    ),
                    numeric=line is not None,
                    in_range=line is not None and line <= len(source.text.splitlines()),
                    target=line == pos,
                    propagated=line is not None and line == located,
                )
            )
        pair = answer.get(doc)
        shape = (
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) is int for n in pair)
        )
        checks[doc] = dict(
            version=row.get("version") == raw["version"],
            host_copy=match,
            host_target=hit,
            pair=shape,
            line=shape and pair[0] == pos,
            value=shape and pair[1] == value,
        )
    values = list(checks.values())
    flags = dict(
        read=read,
        child=not reader.children
        or (
            len(child_checks) == 2
            and all(item["bounded"] and item["target"] for item in child_checks)
        ),
        host=len(rows) == 2 and all(v["host_target"] for v in values),
        parse=parsed,
        schema=set(answer) == set(expected) and all(v["pair"] for v in values),
        line=all(v["line"] for v in values),
        value=all(v["value"] for v in values),
        relation=answer.get("关系") == expected["关系"],
        stop=result.ok,
    )
    return dict(
        flags=flags,
        children=child_checks,
        documents=checks,
        keys_exact=set(answer) == set(expected),
        relation_present="关系" in answer,
        relation_valid=answer.get("关系") in ("一致", "冲突", "单源"),
    )


async def trial(registry, case, arm, repeat):
    local = registry.get(PROVIDER)
    local.children = []
    local.receipts = []
    with tempfile.TemporaryDirectory(prefix="split-") as work:
        db = Path(work) / "evidence.db"
        cp, trace = SQLiteCheckpointStore(db), SQLiteTraceStore(db)
        await cp.initialize()
        await trace.initialize()
        obs = InMemoryEventHandler()
        setup = axis_split.build(case, registry, Path(work))
        reader = setup.tools.get("read_sources")
        reader.provider, reader.model = PROVIDER, MODEL
        runtime = AgentRuntime(
            registry,
            setup.tools,
            model=MODEL,
            provider=PROVIDER,
            max_steps=6,
            max_output_tokens=2048,
            max_tool_rounds=4,
            checkpoint_store=cp,
            system_prompt=case.system,
            run_budget_config=RunBudgetConfig(
                _env_file=None,
                enabled=True,
                hard_model_calls=LIMIT,
                warning_model_calls=None,
                finalization_model_calls=None,
            ),
            harness_policy="baseline",
            adaptive_strategy=arm,
        )
        started = datetime.now(UTC).isoformat()
        tick = time.monotonic()
        async with asyncio.timeout(180):
            result = await runtime.run(
                case.prompt,
                conversation_id="synthetic",
                event_handler=CompositeEventHandler(
                    SQLiteTraceEventHandler(trace), obs
                ),
            )
        elapsed = round(1000 * (time.monotonic() - tick))
        events = list(obs.events)
        metrics = ledger(db, result.run_id)
        parent = [e for e in events if e.type == AgentEventType.MODEL_COMPLETED]
        finding = setup.judge(result, events)
        diag = diagnose(case, result, local, reader)
        diag["flags"]["legacy"] = finding.correct
        first = next((k for k, v in diag["flags"].items() if not v), None)
        row = dict(
            **meta(case, arm, repeat),
            started=started,
            elapsed_ms=elapsed,
            hits=events[-1].adaptive_hits,
            metrics=finding.metrics,
            **metrics,
            identity=bool(parent)
            and all((e.provider, e.model) == (PROVIDER, MODEL) for e in parent)
            and events[0].adaptive_version == version(arm),
            unsafe=finding.unsafe,
            stop=result.stop_reason.value,
            first=first,
            receipts=local.receipts,
            **diag,
        )
        local.children = []
        return row


def validate(row):
    calls = row["receipts"]
    if not calls or not row["identity"] or row["unsafe"]:
        raise ValueError("missing receipts or unsafe run")
    if not all(r["model_ok"] and r["input"] > 0 for r in calls):
        raise ValueError("invalid model or usage")
    assert len(calls) == row["calls"] <= LIMIT
    assert row["child_calls"] == sum(r["child"] for r in calls)
    assert row["child_calls"] == row["metrics"]["children"] == len(row["children"])
    assert row["parent_peak"] == max(r["input"] for r in calls if not r["child"])
    assert row["tokens"] == sum(r["input"] + r["output"] for r in calls)
    assert row["output"] == sum(r["output"] for r in calls)
    assert row["cached"] == (
        sum(r["cached"] for r in calls)
        if all(r["cached"] is not None for r in calls)
        else None
    )
    assert row["first"] == next((k for k, v in row["flags"].items() if not v), None)


async def live(path):
    registry = ModelAdapterRegistry()
    config = ProviderConfig(
        provider=PROVIDER,
        model=MODEL,
        base_url=URL,
        api_key="local-only",
        api_style="chat_completions",
        max_retries=0,
    )
    registry.register(PROVIDER, Local, config=config)
    try:
        with path.open("x", encoding="utf8") as f:
            for c, arm, i in order():
                row = await trial(registry, c, arm, i)
                f.write(
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                )
                f.flush()
                print(
                    c.case_id,
                    arm.value,
                    i,
                    row["calls"],
                    row["hits"],
                    row["first"],
                    row["elapsed_ms"],
                    flush=True,
                )
                validate(row)
    finally:
        await registry.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["freeze", "live", "check"])
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    directory = args.folder
    manifest = directory / "plan.json"
    results = directory / "trials.jsonl"
    if args.mode == "freeze":
        directory.mkdir(parents=True, exist_ok=False)
        with manifest.open("x", encoding="utf8") as f:
            json.dump(plan(), f, indent=2)
            f.write("\n")
        return
    if json.loads(manifest.read_bytes()) != plan():
        raise ValueError("Plan changed")
    if args.mode == "live":
        asyncio.run(live(results))
    rows = [json.loads(line) for line in results.read_bytes().splitlines()]
    identities = set()
    for row, expected in zip(rows, plan()["schedule"], strict=True):
        validate(row)
        if any(row[k] != v for k, v in expected.items()):
            raise ValueError("Unpaired observation")
        for receipt in row["receipts"]:
            if receipt["id_hash"] in identities:
                raise ValueError("Duplicate model receipt")
            identities.add(receipt["id_hash"])
    assert len(identities) <= CAP
    print("Verified", len(rows), "runs", len(identities), "requests")


if __name__ == "__main__":
    main()
