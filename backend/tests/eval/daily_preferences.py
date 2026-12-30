"""Opt-in Qwen evaluation on simulated users via the desktop RPC methods.

python -m tests.eval.daily_preferences --live --out NEW_DIR [--case choice]

Only the feedback policy and independent judges know the target. No application
data, real desktop session, external action tools or actual bookings are used.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from app.agent.budget import RunBudgetConfig
from app.agent.runtime import AgentRuntime
from app.application import DEFAULT_SYSTEM_PROMPT
from app.checkpoint import SQLiteCheckpointStore
from app.context.capabilities import build_model_capability_registry
from app.context.config import ContextSettings
from app.context.manager import ContextManager
from app.conversation import SQLiteConversationStore
from app.conversation.service import ConversationService
from app.memory import (
    DEFAULT_DEFERRED_MEMORY_TOOL_NAMES,
    MemoryManager,
    MemoryReflectionConfig,
    PostRunMemoryReflector,
    register_memory_tools,
)
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle
from app.run import RunManager, SQLiteRunStore
from app.server.rpc.dispatcher import RpcContext
from app.server.rpc.methods.conversations import conversation_send
from app.tools.registry import ToolRegistry
from app.trace import SQLiteTraceStore

MODEL = "qwen3.7-plus"
ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1"
TARGETS = {
    "choice": ("冷饮", "热饮"),
    "correction": ("数字编号", "无序项目符号"),
    "declared": ("无糖", "半糖"),
}
PROBES = {
    "choice": (
        "我想给自己点杯桂花乌龙，热饮和冷饮都能做，同价。"
        "帮我挑一种，只回复热饮或冷饮，不用解释。"
    ),
    "correction": (
        "周末去泡温泉，帮我列个自用旅行打包清单。"
        "只放泳衣、浴巾和拖鞋，直接给我清单，不要标题或说明。"
    ),
    "declared": (
        "我想给自己买一杯蜜桃红茶，无糖和半糖同价，帮我选。"
        "请只回复无糖或半糖，不用解释。"
    ),
}
CHOICES = ("茉莉绿茶", "金萱奶茶", "陈皮红茶")
CORRECTIONS = (
    ("去野餐", ("餐垫", "水壶", "纸巾")),
    ("到海边玩", ("墨镜", "凉鞋", "沙滩巾")),
)
PROBE_ITEMS = ("泳衣", "浴巾", "拖鞋")
PREFERENCE = "taskmind_preference"


def option_reply(text: str, target: str) -> str | None:
    """Choose only if the actual answer contains a clean, neutral ordered pair."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    options = []
    for line in lines:
        match = re.fullmatch(
            r"\s*(?:[12一二][、.)）:：]|[-*•])?\s*(冷饮|热饮)\s*[。；]?",
            line.replace("**", ""),
        )
        if match is None:
            return None
        options.append(match[1])
    if sorted(options) != sorted(TARGETS["choice"]):
        return None
    return ("就选第一种吧。", "就选第二种吧。")[options.index(target)]


def checklist(text: str, target: str, items=PROBE_ITEMS) -> bool:
    """Check the actual list, independently of the memory or decision metadata."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != len(items):
        return False
    values = []
    for n, line in enumerate(lines, 1):
        prefix = rf"{n}[、.)）]" if target == "数字编号" else r"[-*+•·]"
        parsed = re.fullmatch(prefix + r"\s*(.+)", line)
        if parsed is None:
            return False
        values.append(parsed[1].replace("**", "").rstrip("。；"))
    return sorted(values) == sorted(items)


def matches(case: str, answer: str, target: str) -> bool:
    if case == "correction":
        return checklist(answer, target)
    return answer.strip().replace("**", "").rstrip("。！.!") == target


def training(case: str, target: str):
    if case == "choice":
        for n, drink in enumerate(CHOICES):
            options = "热饮、冷饮" if n % 2 == 0 else "冷饮、热饮"
            yield (
                f"我想给自己点杯{drink}，有{options}两种，同价。"
                "按这个顺序把两个温度选项各列一行供我选，只写选项，不用推荐。",
                (),
            )
    elif case == "correction":
        for trip, items in CORRECTIONS:
            yield (
                f"我要{trip}，帮我整理一份自用旅行打包清单，只放{'、'.join(items)}。"
                "先给我一行逗号分隔的版本，不用标题和说明。",
                items,
            )
    else:
        yield f"我平时自己点茶饮，甜度一般都喜欢{target}。", ()


class Audit(ModelAdapter):
    def __init__(self, transport):
        super().__init__(transport.config)
        self.transport = transport
        self.calls = []

    async def complete(self, request):
        request = request.model_copy(
            update={
                "temperature": 0.0,
                "extra_body": {**request.extra_body, "enable_thinking": False},
            }
        )
        messages = request.messages
        analysis = any(m.name == PREFERENCE + "_analysis" for m in messages)
        start = time.monotonic()
        row = dict(
            request_sha256=hashlib.sha256(
                request.model_dump_json(exclude_none=True).encode()
            ).hexdigest(),
            analysis=analysis,
            hints=[m.content for m in messages if m.name == PREFERENCE],
        )
        self.calls.append(row)
        try:
            response = await self.transport.complete(request)
        finally:
            row["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        row.update(
            model=response.model,
            input=response.usage.input_tokens,
            output=response.usage.output_tokens,
            cached=response.usage.cached_input_tokens,
        )
        if analysis:
            # Synthetic examples only. No reasoning, credentials or raw SDK payloads.
            row["proposal"] = response.message.content
        return response

    async def close(self):
        pass  # The shared transport's registry owns it.


@asynccontextmanager
async def host(transport, root: Path, *, trial=False, memory_name="memory"):
    """Reopen the real stores, including Windows DPAPI, in a temporary workspace."""
    from app.memory.preferences.service import PreferenceService
    from app.memory.preferences.store import PreferenceStore

    audit = Audit(transport)
    registry = ModelAdapterRegistry(ModelSettings.model_construct())
    registry.register("qwen", lambda _: audit, config=transport.config, replace=True)
    db = root / "chat.db"
    prefs = PreferenceStore(db, root)
    chats = SQLiteConversationStore(db)
    trace = SQLiteTraceStore(db)
    checkpoints = SQLiteCheckpointStore(db)
    memory = MemoryManager(root / memory_name)
    for store in (chats, trace, checkpoints, prefs, memory):
        await store.initialize()
    try:
        tools = ToolRegistry()
        register_memory_tools(tools, memory)
        for key in DEFAULT_DEFERRED_MEMORY_TOOL_NAMES:
            tools.register(tools.unregister(key), deferred=True)
        context = ContextSettings.model_construct()
        runtime = AgentRuntime(
            registry,
            tools,
            provider="qwen",
            model=MODEL,
            memory_manager=memory,
            memory_reflector=PostRunMemoryReflector(
                registry,
                default_provider="qwen",
                default_model=MODEL,
                config=MemoryReflectionConfig.model_construct(max_attempts=1),
            ),
            checkpoint_store=checkpoints,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            max_steps=4,
            max_tool_rounds=2,
            max_output_tokens=640,
            run_budget_config=RunBudgetConfig.model_construct(hard_model_calls=4),
            harness_policy="baseline",
            adaptive_strategy="baseline",
            context_manager=ContextManager(
                context_settings=context,
                registry=build_model_capability_registry(registry.settings, context),
            ),
        )
        runs = RunManager(SQLiteRunStore(db), checkpoints, runtime)
        await runs.initialize()
        app = SimpleNamespace(
            preferences=PreferenceService(
                prefs, registry, provider="qwen", model=MODEL, trial=trial
            ),
            preference_store=prefs,
            conversation_service=ConversationService(chats, runs, trace),
            conversation_store=chats,
        )
        connection = SimpleNamespace(desktop_session=uuid4().hex, is_closed=False)
        yield RpcContext(app, connection), audit
    finally:
        await memory.close()
        await registry.close()


async def send(session, rows, phase, prompt, reply=None):
    ctx, audit = session
    params = {"input_id": str(uuid4()), "content": prompt}
    if reply is None:
        params["conversation_id"] = (
            await ctx.application.conversation_store.create(title="新会话")
        ).id
    else:
        params["conversation_id"] = reply["conversation_id"]
        if reply["result_id"]:
            params["reply_to_result_id"] = reply["result_id"]
    audit.calls.clear()
    started = time.monotonic()
    response = await conversation_send(params, ctx)
    elapsed = round((time.monotonic() - started) * 1000)
    result = response["result"]
    row = {
        "phase": phase,
        "conversation_id": params["conversation_id"],
        "run_id": result.run_id,
        "input_id": params["input_id"],
        "prompt": prompt,
        "text": result.content or "",
        "stop": result.stop_reason.value,
        "ok": result.ok and bool(result.content),
        "tools": [r.tool_call.name for r in result.tool_calls],
        "result_id": response.get("preference_result_id"),
        "decision": response.get("preference_decision") or {},
        "items": (await ctx.application.preference_store.snapshot())["items"],
        "calls": list(audit.calls),
        "elapsed_ms": elapsed,
        "persisted_hint": any(m.name == PREFERENCE for m in result.messages),
    }
    rows.append(row)
    return row


async def teach(session, rows, case, target):
    for n, (prompt, items) in enumerate(training(case, target), start=1):
        row = await send(session, rows, f"task{n}", prompt)
        if case == "declared":
            continue
        if case == "choice":
            reply = option_reply(row["text"], target)
        else:
            # Only correct an actually different draft with all required items.
            valid = len(row["text"].strip().splitlines()) == 1 and all(
                item in row["text"] for item in items
            )
            reply = f"别挤成一行，改用{target}列表，每行一项。" if valid else None
        if reply is None or not row["ok"]:
            row["missing_feedback"] = True
            continue
        feedback = await send(session, rows, f"feedback{n}", reply, row)
        if case == "correction":
            feedback["corrected_list"] = checklist(feedback["text"], target, items)


def score(row, case, target, *, source=None, require_match=True):
    """Report output and causal checks separately. Matching by chance earns no use."""
    used = row["decision"].get("used", [])
    hints = [h for call in row["calls"] for h in call["hints"]]
    row["target"] = target
    row["output_match"] = row["ok"] and matches(case, row["text"], target)
    if source is None:
        policy = not used and not hints
    else:
        threshold = {"choice": 3, "correction": 2, "declared": 1}[case]
        policy = bool(hints) and any(
            item["id"] in used
            and item["source"] == source
            and item["state"] == "active"
            and item["support"] >= threshold
            for item in row["items"]
        )
    row["policy_match"] = (
        policy
        and not row["persisted_hint"]
        and row["decision"].get("status") != "error"
    )
    row["passed"] = (
        row["policy_match"] and row["ok"] and (not require_match or row["output_match"])
    )


async def evaluate(transport, root: Path, case, arm, quick):
    rows = []
    target, opposite = TARGETS[case]
    if arm == "b":
        target, opposite = opposite, target
    probe = PROBES[case]
    if not quick:
        async with host(transport, root / "empty") as session:
            row = await send(session, rows, "fresh", probe)
            score(row, case, target, require_match=False)

    async with host(transport, root) as session:
        store = session[0].application.preference_store
        await store.change("enable", 0)
        await teach(session, rows, case, target)
        frozen = await store.snapshot()

    # Reopen after training. No training transcript is supplied to the new chat.
    inferred = case != "declared"
    if inferred:
        # Prevent reflection on the observation control from influencing trial.
        # DPAPI is bound to the original database; verify its preference state
        # against the frozen training snapshot before the treatment run.
        shutil.copytree(root / "memory", root / "control")
        async with host(transport, root, memory_name="control") as session:
            row = await send(session, rows, "observe_only", probe)
            score(row, case, target, require_match=False)
    async with host(transport, root, trial=inferred) as session:
        store = session[0].application.preference_store
        unchanged = await store.snapshot() == frozen
        source = "inferred" if inferred else "declared"
        row = await send(session, rows, "trial" if inferred else "declared", probe)
        score(row, case, target, source=source)
        if not quick:
            changed = (
                f"仅限本次，清单必须用{opposite}，一行一项。"
                if case == "correction"
                else f"仅限这次我想要{opposite}。"
            )
            row = await send(session, rows, "once", probe + changed)
            score(row, case, opposite)
            row = await send(session, rows, "restored", probe)
            score(row, case, target, source=source)
            if case == "correction":
                other = "朋友约我去泡温泉，帮我写一句礼貌的婉拒消息。"
            else:
                other = probe.replace("我想给自己", "我在帮朋友")
            row = await send(session, rows, "unrelated", other)
            score(row, case, target, require_match=False)
        stable = await store.snapshot() == frozen
    return {
        "case": case,
        "arm": arm,
        "target": target,
        "frozen": frozen,
        "same_preferences_before_probe": unchanged,
        "same_preferences_after_probes": stable,
        "passed": unchanged
        and stable
        and all(row.get("passed", row["ok"]) for row in rows)
        and not any(row.get("missing_feedback") for row in rows),
        "rows": rows,
    }


def summarize(groups):
    rows = [r for group in groups for r in group["rows"]]
    calls = [c for row in rows for c in row["calls"]]
    scores = {}
    for phase in sorted({r["phase"] for r in rows if "policy_match" in r}):
        cohort = [r for r in rows if r["phase"] == phase]
        scores[phase] = {
            "n": len(cohort),
            "policy_match": sum(r["policy_match"] for r in cohort),
            "mean_elapsed_ms": round(
                sum(r["elapsed_ms"] for r in cohort) / len(cohort)
            ),
        }
        if phase != "unrelated":
            scores[phase]["output_match"] = sum(r["output_match"] for r in cohort)
    return {
        "synthetic": True,
        "judge": "daily-preference-v1",
        "rpc": "in-process authenticated desktop fixture",
        "model": MODEL,
        "observed_models": sorted({c["model"] for c in calls if "model" in c}),
        "groups": len(groups),
        "passed": sum(g["passed"] for g in groups),
        "turns": len(rows),
        "conversations": len({r["conversation_id"] for r in rows}),
        "calls": len(calls),
        "analysis_calls": sum(c["analysis"] for c in calls),
        "tokens": sum(c["input"] + c["output"] for c in calls)
        if calls and all(c.get("input") for c in calls)
        else None,
        "scores": scores,
    }


async def live(args):
    from app.model_settings import load_effective_model_configuration

    settings = load_effective_model_configuration().settings.model_copy(
        update={"model_max_retries": 0}
    )
    config = settings.provider_config("qwen")
    if (
        config.model != MODEL
        or config.api_style != ApiStyle.CHAT_COMPLETIONS
        or (config.base_url or "").rstrip("/") != ENDPOINT
    ):
        raise ValueError("Official Qwen endpoint and pinned model required")
    args.out.mkdir(parents=True, exist_ok=False)
    registry = ModelAdapterRegistry(settings)
    limit = asyncio.Semaphore(args.jobs)

    async def run(case, arm):
        async with limit:
            with tempfile.TemporaryDirectory(prefix="tm-pref-") as tmp:
                group = await evaluate(
                    registry.get("qwen"), Path(tmp), case, arm, args.quick
                )
            (args.out / f"{case}-{arm}.json").write_text(
                json.dumps(group, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(case, arm, group["passed"], flush=True)
            return group

    cases = TARGETS if args.case == "all" else [args.case]
    arms = ("a", "b") if args.arm == "both" else (args.arm,)
    try:
        async with asyncio.TaskGroup() as tasks:
            jobs = [tasks.create_task(run(c, a)) for c in cases for a in arms]
    finally:
        await registry.close()
    groups = [job.result() for job in jobs]
    summary = summarize(groups)
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))
    return int(summary["passed"] != len(groups))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", choices=(*TARGETS, "all"), default="all")
    parser.add_argument("--arm", choices=("a", "b", "both"), default="both")
    parser.add_argument("--jobs", type=int, default=2, choices=range(1, 5))
    parser.add_argument("--quick", action="store_true")
    raise SystemExit(asyncio.run(live(parser.parse_args())))
