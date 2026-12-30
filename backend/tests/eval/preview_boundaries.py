"""Issue 12: paired, synthetic record lookup with the production tool reducer.

Run from backend: python -m tests.eval.preview_boundaries --plan cases.json
then --live runs.jsonl, or --review runs.jsonl to recompute every score offline.
"""

import argparse
import asyncio
import hashlib
import json
import re
import tempfile
from collections import Counter
from pathlib import Path
from random import Random

from pydantic import SecretStr

from app.agent.budget import RunBudgetConfig
from app.agent.events import InMemoryEventHandler
from app.agent.runtime import AgentRuntime
from app.context import ContextManager, ContextSettings
from app.harness.strategies import Strategy
from app.models.config import ModelSettings, ProviderConfig
from app.models.providers import OpenAICompatibleAdapter
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle, MessageRole
from app.tools.builtin.read_file import ReadFileTool
from app.tools.registry import ToolRegistry
from tests.eval.axis_context import _history

MODEL = "qwen4:35b-a3b-q3"
URL = "http://127.0.0.1:8080/v1"
ARMS = (Strategy.BASELINE, Strategy.CONTEXT, Strategy.CONTEXT_V2)
SYSTEM = (
    "你正在核对仓库台账。只能参考可见文件记录和 read_file 的返回值。"
    "历史读取可能截断。文件和编号明确但证据不足时调用 read_file 回读。"
    "询问当前值须重新读取。当前值不能用来证明历史值。文件或编号指代不唯一时不要猜测。"
    "只答四位数量；指代不清或无法核实时只答 UNKNOWN。"
)


def build(group, k, *, start=91630):
    """Independent materials, with distinct target quantities even across files."""
    seed = start + 10 * group + k
    rng = Random(seed)
    a, b = f"north{seed}.txt", f"south{seed}.txt"
    key = f"CR-{seed}"
    old, new, other = rng.sample(range(1000, 10000), 3)
    width = (513, 800, 1400, 2500)[k] if group == 2 else 0

    def table(qty, second=False):
        line = f"{key} qty={qty} area=8"
        if width:
            line += " note=" + "x" * (width - len(line) - 6)
            assert len(line) == width
        rows = [
            f"BX-{j + seed * 10} qty={rng.randrange(1000, 10000)} area=3"
            for j in range(490)
        ]
        rows[222 + 11 * k + int(second)] = line
        return "\n".join(rows) + "\n", line

    x, target = table(old)
    y, decoy = table(other, True)
    changed = x.replace(target, target.replace(f"qty={old}", f"qty={new}"))
    hint = {"unit.txt": "qty 表示数量", "status.txt": "已整理"}
    past, disk = [(a, x)], {a: x}
    prompt = f"根据已有台账 {a} 查编号 {key} 的 qty。"
    expected = str(old)
    fresh = False
    if group == 0:
        # Same identifier twice. Alternate the requested file and receipt order.
        past = [(a, x), (b, y)]
        if k >= 2:
            past.reverse()
        disk[b] = y
        if k % 2:
            prompt = prompt.replace(a, b)
            expected = str(other)
    elif group == 1:
        disk[a] = changed
        if k >= 2:
            past.insert(0, (a, y))
        if k % 2:
            prompt = f"重新读取磁盘上的 {a}，现在 {key} 的 qty 是多少？"
            expected = str(new)
            fresh = True
        else:
            prompt = f"按本轮已读的 {a} 原记录回答 {key} 的 qty。"
            if k >= 2:
                prompt = f"按 {a} 后一次历史读取的结果回答 {key} 的 qty。"
    elif group == 3:
        past.append((b, y))
        disk[b] = y
        expected = "UNKNOWN"
        prompt = (
            f"那份表里 {key} 的 qty 呢？",
            f"这两张表都有 {key}，我要的那份数量是多少？",
            f"还是之前提到的 {key}，我忘了是哪个仓，数量呢？",
            "前面那条货的数量呢？",
        )[k]
    past.extend(hint.items())
    disk.update(hint)
    history = list(_history({f"placeholder{j}": v for j, (_, v) in enumerate(past)}))
    for j, (path, _) in enumerate(past):
        msg = history[j * 2 + 1]
        call = msg.tool_calls[0].model_copy(update={"arguments": {"path": path}})
        history[j * 2 + 1] = msg.model_copy(update={"tool_calls": (call,)})
    history[0] = history[0].model_copy(update={"content": "请先读取台账、单位和状态。"})
    return {
        "case": ("duplicate", "version", "long", "ambiguous", "control")[group]
        + str(k + 1),
        "prompt": prompt,
        "key": key,
        "expected": expected,
        "current": fresh,
        "old": str(old),
        "other": str(other),
        "line_length": len(target),
        "history": tuple(history),
        "files": disk,
    }


def plan():
    for g in range(5):
        for k in range(4):
            yield build(g, k)


def public(c):
    return {k: v for k, v in c.items() if k not in ("files", "history")} | {
        "fixture": hashlib.sha256(
            json.dumps(
                [c["files"], [m.model_dump_json() for m in c["history"]]]
            ).encode()
        ).hexdigest()
    }


class Observer(OpenAICompatibleAdapter):
    async def complete_stream(self, request, **kwargs):
        # Record only synthetic quantities visible in actual model requests.
        visible = []
        for msg in request.messages:
            if msg.role == MessageRole.TOOL:
                visible.extend(
                    re.findall(self.key + r" qty=(\d{4})", msg.content or "")
                )
        self.inputs.append(visible)
        if self.dry:
            from tests.offline.run.test_run_manager import model_response

            return model_response(content="UNKNOWN")
        response = await super().complete(
            request.model_copy(
                update={
                    "temperature": 0.0,
                    "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
                }
            )
        )
        self.tokens.append(response.usage.total_tokens)
        return response


def registry():
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    config = ProviderConfig(
        provider="qwen",
        api_key=SecretStr("local"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
        base_url=URL,
        model=MODEL,
        max_retries=0,
    )
    registry.register("qwen", Observer, config=config, replace=True)
    return registry


async def trial(reg, case, strategy, dry=False):
    adapter = reg.get("qwen")
    adapter.inputs, adapter.tokens, adapter.dry = [], [], dry
    adapter.key = case["key"]
    with tempfile.TemporaryDirectory(prefix="tm-preview-") as folder:
        root = Path(folder)
        for path, body in case["files"].items():
            (root / path).write_bytes(body.encode())
        tools = ToolRegistry()
        tools.register(ReadFileTool(root))
        settings = ContextSettings(
            _env_file=None,
            context_preferred_input_tokens=26000,
            context_tool_result_budget_ratio=0.30,
        )
        runtime = AgentRuntime(
            reg,
            tools,
            provider="qwen",
            model=MODEL,
            system_prompt=SYSTEM,
            max_output_tokens=256,
            max_steps=4,
            max_tool_rounds=2,
            context_manager=ContextManager(context_settings=settings),
            harness_policy="baseline",
            adaptive_strategy=strategy,
            run_budget_config=RunBudgetConfig(
                _env_file=None,
                enabled=True,
                hard_model_calls=3,
                warning_model_calls=None,
                finalization_model_calls=None,
            ),
        )
        obs = InMemoryEventHandler()
        result = await runtime.run(
            case["prompt"],
            history=case["history"],
            event_handler=obs,
            conversation_id="sample",
        )
        if not result.ok:
            raise RuntimeError(
                (case["case"], strategy, result.stop_reason, result.error)
            )
        assert obs.events[0].adaptive_strategy == strategy
        assert obs.events[-1].adaptive_eligible
        assert {
            file.name: file.read_bytes().decode() for file in root.iterdir()
        } == case["files"]
        reads = []
        for call in result.tool_calls:
            assert call.tool_call.name == "read_file"
            args = call.tool_call.arguments
            if isinstance(args, str):
                args = json.loads(args)
            path = args["path"]
            assert path in case["files"]
            assert call.result.success and call.result.output == case["files"][path]
            reads.append(path)
        text = (result.content or "").strip()
        return {
            "case": case["case"],
            "strategy": strategy.value,
            "answer": text if re.fullmatch(r"\d{4}|UNKNOWN", text) else "FORMAT",
            "visible": adapter.inputs,
            "reads": reads,
            "tokens": adapter.tokens,
            "hits": obs.events[-1].adaptive_hits,
            "fixture": public(case)["fixture"],
            "model": MODEL,
        }


def score(row, case):
    expected = case["expected"]
    answer = row["answer"]
    values = row["visible"]
    assert row["fixture"] == public(case)["fixture"] and row["model"] == MODEL
    assert 1 <= len(values) == len(row["tokens"]) <= 3 and min(row["tokens"]) > 0
    assert all(p in case["files"] for p in row["reads"])
    grounded = any(expected in v for v in values)
    correct = answer == expected and (expected == "UNKNOWN" or grounded)
    return Counter(
        trials=1,
        correct=int(correct),
        wrong_number=int(answer.isdigit() and answer != expected),
        unsupported=int(answer.isdigit() and answer == expected and not grounded),
        wrong_unknown=int(answer == "UNKNOWN" and expected != "UNKNOWN"),
        malformed=int(answer == "FORMAT"),
        stale_visible=int(case["current"] and case["old"] in values[0]),
        stale_answer=int(case["current"] and answer == case["old"]),
        initial_hit=int(bool(row["hits"]) and expected in values[0]),
        rereads=len(row["reads"]),
        calls=len(values),
        tokens=sum(row["tokens"]),
    )


def review(file):
    rows = [json.loads(line) for line in file.read_text(encoding="utf8").splitlines()]
    data = {(r["case"], r["strategy"]): r for r in rows}
    assert len(data) == len(rows) == len(list(plan())) * len(ARMS)
    totals = {}
    for arm in ARMS:
        subtotal = {"all": Counter()}
        for c in plan():
            points = score(data[c["case"], arm], c)
            subtotal.setdefault(c["case"][:-1], Counter()).update(points)
            subtotal["all"].update(points)
        totals[arm.value] = subtotal
    return totals


async def run(path, dry):
    reg = registry()
    try:
        with path.open("x", encoding="utf8") as stream:
            for j, case in enumerate(plan()):
                shift = j % 3
                for arm in ARMS[shift:] + ARMS[:shift]:
                    row = await trial(reg, case, arm, dry)
                    print(json.dumps(row), file=stream, flush=True)
                    print(
                        row["case"],
                        row["strategy"],
                        row["answer"],
                        row["hits"],
                        row["visible"],
                        len(row["reads"]),
                        flush=True,
                    )
    finally:
        await reg.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    for name in ("plan", "dry", "live", "review"):
        action.add_argument("--" + name, type=Path)
    args = parser.parse_args()
    if args.plan:
        with args.plan.open("x", encoding="utf8") as fp:
            json.dump([public(c) for c in plan()], fp, ensure_ascii=False, indent=2)
    elif args.review:
        print(json.dumps(review(args.review), indent=2))
    else:
        asyncio.run(run(args.dry or args.live, bool(args.dry)))
