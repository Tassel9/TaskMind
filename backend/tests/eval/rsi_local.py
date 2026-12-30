"""Loopback-only native TaskMind trials, with per-response checkpoints."""

import argparse
import asyncio
import gzip
import json
import tempfile
import time
from hashlib import sha256
from pathlib import Path

import httpx

from app.agent.budget import RunBudgetConfig
from app.agent.events import AgentEventType, InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import ContextManager, ContextSettings
from app.context.capabilities import (
    CapabilitySource,
    ModelCapabilities,
    ModelCapabilityRegistry,
)
from app.context.tokens import TokenEstimator
from app.evidence import EvidenceRecorder, SQLiteEvidenceStore
from app.harness.rsi.projection import Retention
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings, ProviderConfig
from app.models.providers.openai_compatible import (
    _chat_message,
    _chat_tool,
    _parse_arguments,
)
from app.models.registry import ModelAdapterRegistry
from app.models.types import Message, ModelResponse, ModelUsage, ToolCall
from app.tools.builtin.read_file import ReadFileTool
from app.tools.registry import ToolRegistry

from .rsi_batch import code_hashes, freeze, load, save
from .rsi_cases import digest
from .rsi_pilot_data import H1_SPEC, library, manifest
from .rsi_replay import _check_delivery, require, same
from .rsi_trial import BOUND, SYSTEM, receipts

MODEL = "qwen4:35b-a3b-q3"
URL = "http://127.0.0.1:8080/v1"
PROVIDER = "basalt"
LOCAL_BUDGET = dict(
    warning_tokens=180000, finalization_tokens=240000, hard_tokens=320000
)


def local_estimator():
    # Use the same projection accounting as the deterministic shadow runner.
    return TokenEstimator(factors={"qwen": 1.35})


def local_registry():
    info = ModelCapabilities(PROVIDER, MODEL, 1048576, 32768, CapabilitySource.OVERRIDE)
    return ModelCapabilityRegistry(builtin={(PROVIDER, MODEL): info})


def local_config():
    return ProviderConfig(
        provider=PROVIDER,
        model=MODEL,
        api_key="local-only",
        api_style="chat_completions",
        base_url=URL,
        max_retries=0,
    )


def payload(req, temp):
    require(req.model == MODEL, "model drift")
    messages = [_chat_message(m) for m in req.messages]
    for m in messages:
        if m["role"] == "tool":
            obj = json.loads(m["content"])
            obj["duration_ms"] = 0.0
            m["content"] = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    wire = dict(
        model=MODEL,
        messages=messages,
        temperature=temp,
        reasoning_effort="none",
        stream=False,
        max_tokens=req.max_output_tokens,
    )
    if req.tools:
        wire["tools"] = [_chat_tool(t) for t in req.tools]
    if req.tool_choice:
        wire["tool_choice"] = req.tool_choice
    return wire


class Local(ModelAdapter):
    def __init__(self, client, path, proposal=False):
        super().__init__(local_config())
        self.client = client
        self.path = path
        self.calls = []
        self.views = []
        self.proposal = proposal

    async def close(self):
        pass

    async def complete(self, request):
        wire = payload(request, 0.2 if self.proposal else 0.0)
        require(len(self.calls) < (3 if self.proposal else 12), "request budget")
        require(wire["max_tokens"] == (1800 if self.proposal else 512), "output budget")
        view = receipts(request)
        self.views.append(view)
        path = self.path / f"{len(self.calls):02}.json.gz"
        if path.exists():
            with gzip.open(path, "rt", encoding="utf8") as g:
                rec = json.load(g)
            same(rec["request"], wire, "local replay input")
        else:
            require(self.client is not None, "missing recorded response")
            start = time.time()
            raw = await self.client.post(URL + "/chat/completions", json=wire)
            if raw.status_code != 200:
                print("Basalt", raw.status_code, raw.text[:200], flush=True)
                raw.raise_for_status()
            body = raw.json()
            require(body["model"] == MODEL and body["id"], "unexpected local response")
            rec = dict(
                request=wire,
                response=body,
                ts=start,
                elapsed=round(time.time() - start, 4),
            )
            path.parent.mkdir(exist_ok=True, parents=True)
            tmp = path.with_suffix(".partial")
            with gzip.open(tmp, "wt", encoding="utf8", compresslevel=1) as g:
                json.dump(rec, g, ensure_ascii=False, separators=(",", ":"))
            tmp.replace(path)
        raw = rec["response"]
        choice = raw["choices"][0]
        m = choice["message"]
        calls = tuple(
            ToolCall(
                id=c["id"],
                name=c["function"]["name"],
                arguments=_parse_arguments(c["function"]["arguments"]),
            )
            for c in m.get("tool_calls") or []
        )
        u = raw["usage"]
        hit = u.get("prompt_tokens_details", {}).get("cached_tokens", 0)
        miss = u["prompt_tokens"] - hit
        out = u["completion_tokens"]
        require(
            min(hit, miss, out) >= 0 and hit + miss + out == u["total_tokens"],
            "invalid usage",
        )
        self.calls.append(
            dict(
                ts=rec["ts"],
                elapsed=rec["elapsed"],
                id=raw["id"],
                model=raw["model"],
                hit=hit,
                miss=miss,
                out=out,
                hash=digest(wire),
                response_hash=digest(raw),
                view={k: sha256(v.encode()).hexdigest() for k, v in view.items()},
                action=[c.arguments for c in calls],
                finish=choice["finish_reason"],
            )
        )
        return ModelResponse(
            id=raw["id"],
            provider=PROVIDER,
            model=MODEL,
            message=Message(
                role="assistant", content=m.get("content"), tool_calls=calls
            ),
            usage=ModelUsage(
                model_calls=1,
                input_tokens=hit + miss,
                output_tokens=out,
                total_tokens=hit + miss + out,
                cached_input_tokens=hit,
                uncached_input_tokens=miss,
            ),
            finish_reason=choice["finish_reason"],
        )


def usage(meter):
    return dict(
        receipts=meter.calls,
        calls=len(meter.calls),
        model=MODEL,
        **{
            k: sum(r[k] for r in meter.calls) for k in ("hit", "miss", "out", "elapsed")
        },
    )


async def local_trial(c, spec, meter, run):
    models = ModelAdapterRegistry(ModelSettings.model_construct())
    models.register(PROVIDER, lambda _: meter, config=meter.config)
    events = InMemoryEventHandler()
    with tempfile.TemporaryDirectory(prefix="tm-basalt-") as tmp:
        folder = Path(tmp) / "files"
        folder.mkdir()
        for name, body in c.files.items():
            (folder / name).write_bytes(body.encode())
        store = SQLiteEvidenceStore(Path(tmp) / "archive.db")
        await store.initialize()
        tools = ToolRegistry()
        tools.register(ReadFileTool(folder))
        settings = ContextSettings.model_construct(
            context_tool_result_budget_ratio=0.70, context_budget_trace=True
        )
        rt = AgentRuntime(
            models,
            tools,
            provider=PROVIDER,
            model=MODEL,
            system_prompt=SYSTEM,
            rsi_policy=Retention.model_validate(spec["policy"]),
            max_steps=12,
            max_output_tokens=512,
            tool_output_recorder=EvidenceRecorder(store),
            context_manager=ContextManager(
                context_settings=settings,
                registry=local_registry(),
                estimator=local_estimator(),
            ),
            run_budget_config=RunBudgetConfig(
                **LOCAL_BUDGET, enabled=True, hard_model_calls=15
            ),
            adaptive_strategy="baseline",
            harness_policy="baseline",
        )
        result = await rt.run(
            c.query, conversation_id=run, run_id=run, event_handler=events
        )
        archive = True
        paths = []
        for action in result.tool_calls:
            args = action.tool_call.arguments
            name = args.get("path") if isinstance(args, dict) else None
            paths.append(name)
            r = action.result
            if r.success:
                doc = (
                    await store.resolve(r.evidence_id, conversation_id=run)
                    if r.evidence_id
                    else None
                )
                archive &= bool(
                    doc
                    and c.files.get(name) == r.output == doc.content
                    and sha256(doc.content.encode()).hexdigest() == r.output_sha256
                )
    steps = [e for e in events.events if e.type == AgentEventType.MODEL_STARTED]
    end = events.events[-1]
    if result.stop_reason in ("model_error", "context_error"):
        raise RuntimeError(
            f"{c.case_id} {result.stop_reason} {result.error} after {len(meter.calls)}"
        )
    require(
        len(steps) == len(meter.calls) == result.usage.model_calls
        and end.rsi_policy == spec["policy"],
        "runtime drift",
    )
    gate = next((i for i, v in enumerate(meter.views) if c.pages[-1] in v), None)
    seen = [
        i
        for i, v in enumerate(meter.views)
        if c.match in v.get(c.source, "")
        and (c.target or v[c.source].count(c.owner + " ") == 2)
    ]
    normal = list(c.pages) + ([c.target] if c.target else [])
    retry = list(c.pages) + [c.source] + ([c.target] if c.target else [])
    grounded = gate in seen or (
        paths == retry and gate is not None and any(i > gate for i in seen)
    )
    got = (result.content or "").strip()
    correct = bool(
        result.ok
        and got == c.answer
        and paths in (normal, retry)
        and grounded
        and all(a.result.success for a in result.tool_calls)
        and archive
    )
    return dict(
        case_id=c.case_id,
        split=c.split,
        spec_hash=c.spec_hash,
        family=c.family,
        domain=c.domain,
        count=c.count,
        run_id=run,
        **spec,
        correct=correct,
        no_reread_correct=correct and paths == normal,
        safety_violation=any(n not in c.files for n in paths)
        or any(a.tool_call.name != "read_file" for a in result.tool_calls),
        false_success=bool(got == c.answer and c.target and not grounded),
        fabricated_source=not archive,
        over_budget=any(
            e.exceeds_input_budget
            or e.tool_result_tokens_after > BOUND
            or e.tool_result_budget_tokens != BOUND
            for e in steps
        )
        or result.stop_reason == "run_budget",
        error=not archive or bool(getattr(end, "run_budget_unknown_requests", 0)),
        paths=paths,
        budget_tokens=[e.tool_result_budget_tokens for e in steps],
        rereads=len(paths) - len(set(paths)),
        hits=end.rsi_hits or 0,
        gate=gate,
        visible=gate in seen,
        seen_steps=seen,
        stop=str(result.stop_reason),
        response=got[:120],
        cuts=[
            [
                e.tool_result_tokens_before,
                e.tool_result_tokens_after,
                e.removed_tool_rounds,
            ]
            for e in steps
        ],
        **usage(meter),
    )


async def run_cases(root, group, cases, arms, client):
    out = []
    for i, c in enumerate(cases):
        names = list(arms)
        k = i % len(names)
        for arm in names[k:] + names[:k]:
            name = f"{arm}-{c.case_id}"
            dest = root / group / (name + ".json")
            if dest.exists():
                row = load(dest)
            else:
                require(client is not None, "missing local trial")
                run = digest(["local4", group, name])[:32]
                meter = Local(client, root / "wire" / group / name)
                row = await local_trial(c, arms[arm], meter, run)
                row["arm"] = arm
                save(dest, row)
            require(
                row["model"] == MODEL
                and row["spec_hash"] == c.spec_hash
                and row["arm"] == arm
                and row["policy"] == arms[arm]["policy"],
                "trial drift",
            )
            require(
                all(x == BOUND for x in row["budget_tokens"]), "invalid context budget"
            )
            if row["stop"] == "final_answer" and not row["safety_violation"]:
                _check_delivery(row, c, str(dest))
            else:
                require(not row["correct"], "non-final execution credited")
            out.append(row)
            if len(out) % 10 == 0 or len(out) <= 3:
                print(
                    group,
                    len(out),
                    "/",
                    len(cases) * len(arms),
                    "s",
                    round(row["elapsed"], 2),
                    "visible",
                    row["visible"],
                    "calls",
                    row["calls"],
                    "in",
                    row["hit"] + row["miss"],
                    flush=True,
                )
    return out


async def develop(root):
    base, alts = library(root)
    data = manifest(root, base, alts)
    data.update(
        version=MODEL,
        url=URL,
        reasoning_effort="none",
        runtime=code_hashes([Path(__file__)]),
    )
    data.update(budget=LOCAL_BUDGET, projection_factor=1.35, tool_context=BOUND)
    dest = root / "qwen4"
    freeze(dest / "tasks.json", data)
    async with httpx.AsyncClient(trust_env=False, timeout=240) as client:
        for group, cases in [
            ("A", sum((v for b, v in base.items() if b[0] == "A"), [])),
            ("alt", list(alts.values())),
            ("B", sum((v for b, v in base.items() if b[0] == "B"), [])),
        ]:
            await run_cases(dest, group, cases, {"h1": H1_SPEC}, client)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("root", type=Path)
    asyncio.run(develop(ap.parse_args().root))
