"""V4.1 parent emits actual tool calls. Include target creation and final answer."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import tempfile
import time
from pathlib import Path

from app.agent.runtime import AgentRuntime
from app.agents_tools import register_agent_tools
from app.delegation import Supervisor
from app.models.adapter import ModelAdapter
from app.models.registry import ModelAdapterRegistry
from app.tools.registry import ToolRegistry
from tests.eval.delegation_contracts import CONSUMER, cases, matches
from tests.eval.memory_live import ALIAS, FP, Flash, dump, hashed

SYSTEM = (
    "你是父 Agent。严格按用户指定的流程逐次调用工具，每步等返回再调用下一步。"
    "必须由两个不同的子会话完成提取与验收。不得自行计算或修改答案。"
    "只输出验收子任务返回的 JSON，不要 Markdown。"
)
STRATEGY = {
    "parent": (
        "先 delegate_agent 委派提取。等结果返回后再 delegate_agent 新建验收子会话，"
        "在第二个 task 中一并转发提取结果全文和验收要求。不传 session_id "
        "或 deliver_to。"
    ),
    "direct": (
        "先 open_agent_session 创建验收子会话。再 delegate_agent 新建提取子会话，"
        "只传 task 和指向验收子会话的 deliver_to。成功后 delegate_agent 在验收子会话上"
        "通过 session_id 委派验收，task 只传验收要求，契约已经送达。"
    ),
}


class NonStreaming(ModelAdapter):
    def __init__(self, client):
        super().__init__(client.config)
        self.client = client

    async def complete(self, request):
        return await self.client.complete(request.model_copy(update={"temperature": 0}))

    async def close(self):
        pass


PREPARED = {
    "parent": (
        "先 delegate_agent 新建提取子会话。等结果返回后再 delegate_agent，"
        "传入验收子会话的 session_id，在 task 中一并转发提取结果全文和验收要求。"
        "不传 deliver_to。"
    ),
    "direct": (
        "先 delegate_agent 新建提取子会话，只传 task 和指向验收子会话的 deliver_to。"
        "成功后 delegate_agent 在验收子会话上通过 session_id 委派验收，"
        "task 只传验收要求，契约已经送达。"
    ),
}


async def run_arm(case, mode, api, s, reg, prepared):
    registry = ToolRegistry()
    register_agent_tools(registry, s)
    parent = AgentRuntime(
        reg,
        registry,
        provider="deepseek",
        model=ALIAS,
        system_prompt=SYSTEM,
        max_steps=6,
        max_output_tokens=1200,
    )
    started = time.monotonic()
    target = None
    strategy = STRATEGY[mode]
    if prepared:
        target = (await s.open_session(mode, "setup"))["session_id"]
        strategy = f"验收子会话 session_id 为 {target}。" + PREPARED[mode]
    prompt = (
        strategy + "\n提取要求：把以下全部候选版本交给提取子任务，"
        "要求它只输出已批准生产的完整 JSON 对象。\n"
        + case["source"]
        + "\n验收要求："
        + CONSUMER
    )
    api.role = mode
    r = await parent.run(prompt, conversation_id=mode)
    ms = round(1000 * (time.monotonic() - started), 2)
    names = [c.tool_call.name for c in r.tool_calls]
    wanted = (["open_agent_session"] if mode == "direct" and not prepared else []) + [
        "delegate_agent"
    ] * 2
    with s.store.tx(write=False) as db:
        jobs = db.execute(
            "SELECT * FROM jobs WHERE owner=? ORDER BY seq", (mode,)
        ).fetchall()
        links = db.execute(
            "SELECT sender,sid,body,applied FROM inbox WHERE owner=?", (mode,)
        ).fetchall()
    valid = (
        names == wanted
        and all(c.result.success for c in r.tool_calls)
        and len(jobs) == 2
        and jobs[0]["sid"] != jobs[1]["sid"]
        and (target is None or jobs[1]["sid"] == target)
        and all(j["status"] == "completed" for j in jobs)
    )
    if valid and mode == "direct":
        valid = (
            len(links) == 1
            and links[0]["sender"] == jobs[0]["sid"]
            and links[0]["sid"] == jobs[1]["sid"]
            and links[0]["body"] == jobs[0]["output"]
            and links[0]["applied"] == jobs[1]["job"]
            and "output" not in json.loads(r.tool_calls[-2].result.output)
        )
    elif valid:
        valid = not links and (
            "".join(jobs[0]["output"].split()) in "".join(jobs[1]["prompt"].split())
        )
    wire = bool(jobs and matches(jobs[0]["output"], case["wire"]))
    downstream = len(jobs) == 2 and matches(jobs[1]["output"], case["expected"])
    answer = matches(r.content, case["expected"]) and r.ok
    return dict(
        status=r.stop_reason.value,
        answer=r.content,
        ms=ms,
        tool_names=names,
        steps=r.steps,
        flow_ok=valid,
        wire_ok=wire,
        downstream_ok=downstream,
        answer_ok=answer,
        correct=valid and wire and downstream and answer,
    )


async def one(case, i, out, sem, prepared):
    async with sem:
        dest = out / (case["id"] + ".json")
        if dest.exists():
            return
        path = out / (case["id"] + ".calls.json")
        if path.exists():
            path.rename(out / f"{case['id']}.partial-{time.time_ns()}.json")
        api = Flash(path, asyncio.Semaphore(1))
        reg = ModelAdapterRegistry(api.reg.settings)
        adapter = NonStreaming(api.adapter)
        reg.register("deepseek", lambda _: adapter, config=adapter.config, replace=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                s = Supervisor(
                    Path(tmp) / "children.sqlite", reg, provider="deepseek", model=ALIAS
                )
                await s.start()
                arms = {}
                try:
                    for mode in ["direct", "parent"] if i % 2 else ["parent", "direct"]:
                        arms[mode] = await run_arm(case, mode, api, s, reg, prepared)
                finally:
                    await s.close()
                dump(dest, dict(case=case, result=dict(arms=arms)))
                print(
                    case["id"],
                    {
                        k: (v["correct"], v["steps"], v["tool_names"])
                        for k, v in arms.items()
                    },
                    flush=True,
                )
        finally:
            await reg.close()
            await api.reg.close()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--prepared", action="store_true")
    args = parser.parse_args()
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    rows = cases()
    files = [
        Path(__file__),
        *Path("app/delegation").glob("*.py"),
        Path("app/agents_tools.py"),
        Path("app/agent/runtime.py"),
        Path(__file__).with_name("delegation_contracts.py"),
    ]
    plan = dict(
        model=ALIAS,
        fingerprint=FP,
        stage="prepared" if args.prepared else "orchestration",
        cases=hashed(rows),
        files={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
        scoring="tool order + complete handoff + asserted contract + child + final",
        alternate_order=True,
    )
    f = out / "plan.json"
    if f.exists() and json.loads(f.read_bytes()) != plan:
        raise ValueError("Plan mismatch")
    dump(f, plan)
    sem = asyncio.Semaphore(4)
    await asyncio.gather(
        *(one(r, i, out, sem, args.prepared) for i, r in enumerate(rows))
    )


if __name__ == "__main__":
    asyncio.run(main())
