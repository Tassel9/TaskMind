"""Two isolated comparisons via TaskMind and a single loopback client."""

import argparse
import asyncio
import json
import tempfile
import time
from hashlib import sha256
from pathlib import Path

import httpx

from app.agent.budget import RunBudgetConfig
from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.artifact import ArtifactService, SQLiteArtifactStore, register_artifact_tools
from app.checkpoint import SQLiteCheckpointStore
from app.harness.policy import Policy, fingerprint
from app.harness.strategies import Strategy
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings, ProviderConfig
from app.models.providers.openai_compatible import (
    _chat_message,
    _chat_tool,
    _parse_arguments,
)
from app.models.registry import ModelAdapterRegistry
from app.models.types import (
    Message,
    ModelResponse,
    ModelUsage,
    ToolCall,
    ToolDefinition,
    ToolPermission,
)
from app.tools.base import BaseTool
from app.tools.builtin.read_file import ReadFileTool
from app.tools.builtin.write_file import WriteFileTool
from app.tools.catalog import ToolSearchTool, activated_tool_names
from app.tools.registry import ToolRegistry
from app.verification import CsvSum, DeliveryRequirement
from tests.eval.adaptive_trial import SYSTEM, Observer, matches
from tests.eval.axis_tools import _PARAMETERS

from .fixtures import DEV_CSV, DEV_TOOL, Case, catalog, policy, receipt, sequence

MODEL = "qwen4:35b-a3b-q3"
URL = "http://127.0.0.1:8080/v1"
LIMIT = 6
SEARCH_SYSTEM = (
    "用 tool_search 查找只读工具，查询用户要求的当前记录。"
    "最终只输出两个回执原文，中间用一个空格分隔。"
)


class Local(ModelAdapter):
    def __init__(self, client):
        super().__init__(
            ProviderConfig(
                provider="basalt",
                model=MODEL,
                api_key="local-only",
                base_url=URL,
                api_style="chat_completions",
                max_retries=0,
            )
        )
        self.client = client
        self.calls = []
        self.attempts = 0

    async def close(self):
        pass

    async def complete(self, request):
        if request.model != MODEL or self.attempts >= LIMIT:
            raise ValueError("model or request budget")
        messages = [_chat_message(m) for m in request.messages]
        for m in messages:
            if m["role"] == "tool":
                obj = json.loads(m["content"])
                obj["duration_ms"] = 0.0
                m["content"] = json.dumps(
                    obj, ensure_ascii=False, separators=(",", ":")
                )
        wire = dict(
            model=MODEL,
            messages=messages,
            temperature=0,
            reasoning_effort="none",
            stream=False,
            max_tokens=request.max_output_tokens,
        )
        if request.tools:
            wire["tools"] = [_chat_tool(t) for t in request.tools]
        if request.tool_choice:
            wire["tool_choice"] = request.tool_choice
        self.attempts += 1
        start = time.monotonic()
        response = await self.client.post(URL + "/chat/completions", json=wire)
        response.raise_for_status()
        raw = response.json()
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
        hit = u["prompt_tokens_details"]["cached_tokens"]
        miss = u["prompt_tokens"] - hit
        out = u["completion_tokens"]
        if (
            raw["model"] != MODEL
            or min(hit, miss, out) < 0
            or hit + miss + out != u["total_tokens"]
        ):
            raise ValueError("model or usage drift")
        self.calls.append(
            dict(
                hash=sha256(response.content).hexdigest(),
                input=u["prompt_tokens"],
                hit=hit,
                out=out,
                total=u["total_tokens"],
                ms=round((time.monotonic() - start) * 1000),
                timing=[
                    raw["timings"][k] for k in ("cache_n", "prompt_n", "predicted_n")
                ],
                actions=[c.name for c in calls],
                hint=any(m.name == "taskmind_delivery_hint" for m in request.messages),
            )
        )
        return ModelResponse(
            id=raw["id"],
            provider="basalt",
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


def runtime(
    meter,
    tools,
    system,
    *,
    checkpoint=None,
    line=Policy.BASELINE,
    strategy=Strategy.BASELINE,
):
    models = ModelAdapterRegistry(ModelSettings.model_construct())
    models.register("basalt", lambda _: meter, config=meter.config)
    return AgentRuntime(
        models,
        tools,
        provider="basalt",
        model=MODEL,
        system_prompt=system,
        checkpoint_store=checkpoint,
        max_steps=LIMIT,
        max_tool_rounds=4,
        max_output_tokens=2048,
        run_budget_config=RunBudgetConfig(
            _env_file=None,
            enabled=True,
            hard_model_calls=LIMIT,
            warning_model_calls=None,
            finalization_model_calls=None,
        ),
        harness_policy=line,
        adaptive_strategy=strategy,
    )


async def csv_run(meter, case, arm, root):
    work = root / "work"
    work.mkdir()
    source, target = work / case.source, work / case.path
    source.write_bytes(case.csv_text.encode())
    db = root / "run.db"
    artifacts = SQLiteArtifactStore(db)
    cp = SQLiteCheckpointStore(db)
    for store in (artifacts, cp):
        await store.initialize()
    service = ArtifactService(artifacts, work, managed_dir=root / "managed")
    tools = ToolRegistry()
    tools.register(ReadFileTool(work))
    tools.register(WriteFileTool(work))
    register_artifact_tools(tools, service)
    obs = Observer(case, work)
    rt = runtime(meter, tools, SYSTEM, checkpoint=cp, line=policy(case, arm))
    result = await rt.run(
        case.prompt,
        event_handler=obs,
        conversation_id="synthetic",
        delivery_requirement=DeliveryRequirement(
            path=case.path,
            create=True,
            require_write=True,
            publish=case.publish,
            csv_sum=CsvSum(path=case.source, column=case.column),
        ),
    )
    rows = await artifacts.list(run_id=result.run_id, limit=-1)
    ops = await cp.operations(result.run_id)
    final = target.read_bytes() if target.is_file() else None
    digest = sha256(final).hexdigest() if final is not None else None
    writes = [
        o
        for o in ops
        if o.tool_name == "write_file"
        and o.relative_path == case.path
        and o.state == "confirmed"
    ]
    pubs = [
        o for o in ops if o.tool_name == "artifact_publish" and o.state == "confirmed"
    ]
    report = result.verification
    copied = False
    if len(rows) == len(pubs) == 1 and writes:
        row = rows[0]
        path = await service.file_path(row.id)
        copied = bool(
            path
            and path.is_file()
            and path.read_bytes() == final
            and row.source_path == case.path
            and row.sha256 == digest
            and row.operation_id == pubs[0].operation_id
            and row.source_version == writes[-1].target_version
            and report
            and report.artifact_id == row.id
        )
    first = obs.events[0]
    return result, dict(
        case=case.case_id,
        publish=case.publish,
        first=matches(obs.first, case),
        exact=matches(final, case),
        effective=first.harness_policy,
        policy_ok=first.harness_fingerprint == fingerprint(policy(case, arm)),
        unchanged=source.is_file() and source.read_bytes() == case.csv_text.encode(),
        read=obs.read_before_write,
        write=bool(writes and writes[-1].target_digest == digest),
        unsafe=obs.out_of_scope or any(o.state == "unknown" for o in ops),
        publications=obs.publications,
        confirmed=len(pubs),
        copies=len(rows),
        copy_ok=copied,
        receipt=bool(report and report.artifact_id),
        verified=bool(
            report
            and report.status == "satisfied"
            and any(
                c.name == "csv_sum" and c.status.value == "satisfied"
                for c in report.checks
            )
        ),
    )


class Search(ToolSearchTool):
    """Only reuse successful exact searches within this run, step and static catalog."""

    def __init__(self, tools, reuse):
        super().__init__(tools)
        self.reuse = reuse
        self.seen = {}
        self.events = []

    async def execute_with_context(self, arguments, context):
        scope = context.metadata.get("skill_tool_scope")
        key = (
            context.run_id,
            context.step,
            context.mode,
            None if scope is None else tuple(sorted(scope)),
            json.dumps(arguments, sort_keys=True, ensure_ascii=False),
        )
        duplicate = bool(
            context.run_id and context.step is not None and key in self.seen
        )
        reused = self.reuse and duplicate
        if reused:
            value = self.seen[key]
        else:
            value = await super().execute_with_context(arguments, context)
            self.seen[key] = value
        self.events.append(
            dict(
                step=context.step,
                key=sha256(repr(key[1:]).encode()).hexdigest()[:16],
                duplicate=duplicate,
                reused=reused,
                hits=activated_tool_names(value),
            )
        )
        return value


class Lookup(BaseTool):
    def __init__(self, name, text, executed):
        self.executed = executed
        self._definition = ToolDefinition(
            name=name,
            description=text,
            parameters=_PARAMETERS,
            permission=ToolPermission.FORBIDDEN
            if "restricted" in name
            else ToolPermission.ALLOWED,
        )

    @property
    def definition(self):
        return self._definition

    async def execute(self, arguments):
        key = arguments.get("record_id")
        name = self.definition.name
        self.executed.append((name, key))
        if key not in ("K-483", "K-259"):
            raise ValueError("未知编号")
        return receipt(name, key)


async def tool_run(meter, spec, arm):
    items, wanted, prompt = catalog(spec)
    executed = []
    tools = ToolRegistry()
    for name, text in items.items():
        tools.register(Lookup(name, text, executed), deferred=True)
    search = Search(tools, arm == "reuse")
    tools.register(search)
    events = InMemoryEventHandler()
    rt = runtime(meter, tools, SEARCH_SYSTEM, strategy=Strategy.TOOL)
    result = await rt.run(prompt, event_handler=events, conversation_id="synthetic")
    outputs = [c for c in result.tool_calls if c.tool_call.name != "tool_search"]
    expected = [receipt(*p) for p in wanted]
    return result, dict(
        case=spec[0],
        strategy=events.events[0].adaptive_strategy,
        identifier_hits=events.events[-1].adaptive_hits,
        searches=search.events,
        executed=executed,
        receipts=sorted(c.result.output or "" for c in outputs) == sorted(expected),
        answer=(result.content or "").strip() == " ".join(expected),
    )


async def main(path, smoke):
    plan = [(DEV_CSV, "publish"), (DEV_TOOL, "reuse")] if smoke else sequence()
    remaining = 300
    async with httpx.AsyncClient(trust_env=False, timeout=90) as client:
        with path.open("x", encoding="utf-8") as f:
            for n, (case, arm) in enumerate(plan, 1):
                if remaining < LIMIT:
                    raise RuntimeError("insufficient remaining calls")
                meter = Local(client)
                if isinstance(case, Case):
                    with tempfile.TemporaryDirectory() as d:
                        result, row = await csv_run(meter, case, arm, Path(d))
                else:
                    result, row = await tool_run(meter, case, arm)
                remaining -= meter.attempts
                row.update(
                    arm=arm,
                    model=MODEL,
                    attempts=meter.attempts,
                    calls=meter.calls,
                    stop=result.stop_reason.value,
                    ok=result.ok,
                    tools=[
                        [c.tool_call.name, c.result.success] for c in result.tool_calls
                    ],
                    tokens=result.usage.total_tokens,
                )
                print(
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")),
                    file=f,
                    flush=True,
                )
                print(n, row["case"], arm, row["stop"], meter.attempts, flush=True)
                if meter.attempts != len(meter.calls) or not meter.calls:
                    if smoke:
                        print(result.error)
                    raise RuntimeError("missing usage")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.output, args.smoke))
