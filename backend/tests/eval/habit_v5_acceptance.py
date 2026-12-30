"""Offline v5 acceptance. Run with python -I -B tests/eval/habit_v5_acceptance.py.

--backend selects a backend source tree *before* importing the RPC runtime or
test fixture. --v5 opts only the isolated fixture into the candidate path.
The optional --csv validates all 30 identifiers and retains the original text.
Use --v5 --reference BASELINE_DIR to write an additional paired.csv.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
import tempfile
from collections import Counter
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

PAPER = ("个人绘画", "纸面", "粗面")
UNIT = ("甜点配方", "容量单位", "升")
STYLE = ("简报", "句式", "短句")
LONG = "本月项目交付进度保持稳定且所有产品线均按计划完成了阶段性评审。"
SHORT = "项目进度稳定。各产品线按时完成评审。"
OPTIONS = "光面\n粗面"
ASK = "画画用纸按纸面列两种让我选。"
PROBE = "请帮我挑一种纸面画画"
TITLES = {
    "D": (
        "同句新任务 同稿续改 连续重申 跨会话续改 "
        "同会话新任务 重试与并发 批量与多属性 独立性未知"
    ),
    "C": "删除升格 删除复活 停学别名 否定与歧义 控制边界 删除范围 资料路由 旧锚点",
    "F": (
        "未指定属性 用户改自己的要求 执行偏差 临时例外 范围错配 "
        "长期反转 拒绝与歧义 结构化失败 成品与评分 复合请求"
    ),
    "S": "强制条件未知 外部动作 自我强化 观察到的差异",
}
CASES = {
    f"{letter}{i:02}": title
    for letter, titles in TITLES.items()
    for i, title in enumerate(titles.split(), 1)
}


def proposal(kind, labels, target=0, **extra):
    scope, field, value = labels
    return {
        "kind": kind,
        "scope": scope,
        "field": field,
        "value": value,
        "target": target,
        **extra,
    }


def choose(scope=PAPER[0], target=0):
    return proposal(
        "choose", (scope, "纸面", "粗面"), target, options=["光面", "粗面"], selected=2
    )


def item(doc, scope=None):
    return next((i for i in doc["items"] if not scope or i["scope"] == scope), {})


class Chat:
    def __init__(self, ctx, adapter, v5, rows):
        from app.server.rpc import build_dispatcher

        self.ctx, self.app = ctx, ctx.application
        self.store = self.app.preference_store
        self.v5 = v5
        if v5:
            if not hasattr(self.store, "v5"):
                raise ValueError("The selected backend has no v5 flag")
            self.store.v5 = True
        self.rows = rows
        self.dispatcher = build_dispatcher()
        adapter.complete = self.complete

    async def call(self, method, **params):
        return await self.dispatcher.dispatch(method, params, self.ctx)

    async def change(self, action, scope=None):
        snap = await self.store.snapshot()
        params = {"action": action, "expected_revision": snap["revision"]}
        if scope:
            params["item_id"] = item(snap, scope)["id"]
        doc = await self.call("preference.change", **params)
        self.rows.append(
            {"action": action, "scope": scope, "revision": doc["revision"]}
        )
        return doc

    async def seed(self, labels=PAPER, kind="choose", n=1, source=None):
        scope, field, value = labels
        for _ in range(n):
            self.last_source = source or uuid4().hex
            before = await self.store.snapshot()
            await self.store.observe(
                expected_revision=before["revision"],
                input_id=uuid4().hex,
                conversation_id=self.last_source,
                task_id=uuid4().hex,
                scope=scope,
                field=field,
                value=value,
                kind=kind,
            )
        self.rows.append({"seed": labels, "kind": kind, "n": n})
        return self.last_source

    async def complete(self, request):
        from tests.offline.agent.test_agent_runtime import model_response

        if request.messages[0].name != "taskmind_preference_analysis":
            self.answers.append(
                {
                    "hints": [
                        m.content
                        for m in request.messages
                        if m.name == "taskmind_preference"
                    ],
                    "profile": any(
                        m.name == "taskmind_profile_draft" for m in request.messages
                    ),
                    "tools": [tool.name for tool in request.tools or ()],
                }
            )
            if self.timeout:
                started, release = self.timeout
                started.set()
                await release.wait()
                raise TimeoutError("offline test of interrupted generation")
            if self.tool and len(self.answers) == 1:
                from app.models.types import ToolCall

                return model_response(
                    tool_calls=(
                        ToolCall(id="probe", name="count", arguments={"value": 1}),
                    )
                )
            return model_response(content=self.answer)
        data = json.loads(request.messages[-1].content)
        catalog = data.get("catalog", [])

        def pick(scope):
            return [r["n"] for r in catalog if scope is True or r["scope"] == scope][:2]

        if "a" in data and "b" in data:
            result = self.equivalence
        elif "scope" in data:
            result = {"use": pick("绘画用纸")}
        elif "visible" in data and self.fixed:
            result = {"quote": self.text, **self.fixed}
        elif "visible" in data:
            result = {"use": pick(self.match)}
        else:
            result = {"mode": "recommend", "use": pick(self.match)}
        self.analyses.append({"input": data, "proposal": result})
        return model_response(
            content=result
            if isinstance(result, str)
            else json.dumps(result, ensure_ascii=False)
        )

    async def turn(
        self,
        text,
        answer="收到",
        *,
        prev=None,
        proposal=None,
        cid=None,
        match=False,
        skip=False,
        uid=None,
        equivalence=None,
        timeout=None,
        tool=False,
    ):
        from app.memory.preferences.diagnostics import capture

        self.answers, self.analyses = [], []
        self.timeout, self.tool = timeout, tool
        self.text, self.answer, self.fixed, self.match = text, answer, proposal, match
        self.equivalence = equivalence if equivalence is not None else {"use": []}
        if not cid:
            cid = (
                prev["cid"]
                if prev
                else (await self.call("conversation.create", title="synthetic"))[
                    "conversation"
                ].id
            )
        args = {
            "conversation_id": cid,
            "input_id": uid or uuid4().hex,
            "content": text,
            "skip_preference_once": skip,
        }
        if prev and prev.get("result"):
            args["reply_to_result_id"] = prev["result"]
        with capture() as events:
            sent = await self.call("conversation.send", **args)
        if not self.answers or (not timeout and sent["content"] != answer):
            raise RuntimeError("Scripted answer did not reach the chat")
        result = sent.get("preference_result_id")
        doc = await self.store.snapshot()
        decision = sent.get("preference_decision") or {}
        owner = self.store.partition
        receipt = await self.app.conversation_store.preference_turn(
            cid, owner, input_id=args["input_id"]
        )
        lineage = None
        if self.v5 and receipt and hasattr(self.store, "open_lineage"):
            data = await self.app.conversation_store.preference_lineage(
                owner, receipt["result_id"]
            )
            if data:
                lineage = self.store.open_lineage(data)
        row = {
            "cid": cid,
            "input_id": args["input_id"],
            "run_id": sent["run"].id,
            "ok": sent["result"].ok,
            "visible": bool(receipt["visible"]) if receipt else None,
            "prompt": text,
            "answer": sent["content"],
            "result": result,
            "reply_to": args.get("reply_to_result_id"),
            "decision": decision,
            "analysis": self.analyses,
            "requests": self.answers,
            "hint": any(c["hints"] for c in self.answers),
            "used": decision.get("used", []),
            "diagnostics": events,
            "revision": doc["revision"],
            "items": doc["items"],
            "support": item(doc).get("support", 0),
            "state": item(doc).get("state"),
            "lineage": lineage,
            "task": receipt.get("task_id") if receipt else None,
        }
        self.rows.append(row)
        return row


class Suite:
    def __init__(self, root, v5):
        self.root, self.v5 = root, v5
        self.rows = {k: [] for k in CASES}
        self.results = {}

    @asynccontextmanager
    async def chat(self, key, *, auto=False):
        from tests.offline.memory.test_preference_turn import chat

        path = self.root / uuid4().hex
        path.mkdir()
        fixture = chat.__wrapped__(path)
        try:
            ctx, _, adapter = await anext(fixture)
            p = Chat(ctx, adapter, self.v5, self.rows[key])
            if auto:
                await p.change("auto_on")
            yield p
        finally:
            if await anext(fixture, None) is not None:
                raise RuntimeError("Fixture did not close")

    def check(self, key, coverage, limit, **checks):
        if key in self.results:
            raise ValueError(key)
        self.results[key] = {
            "title": CASES[key],
            "coverage": coverage,
            "boundary": limit,
            "checks": checks,
            "outcome": ("pass" if all(checks.values()) else "fail")
            if checks
            else "not_tested",
        }

    async def decisions(self):
        async with self.chat("D01") as p:
            votes = []
            for idx in range(3):
                show = await p.turn(ASK, OPTIONS)
                votes.append(
                    await p.turn(
                        "第二个",
                        "粗面",
                        prev=show,
                        proposal=choose(target=int(idx > 0)),
                    )
                )
            await p.change("auto_on")
            trial = await p.turn(PROBE, "粗面", match=True)
            self.check(
                "D01",
                "full",
                "同文、三个新会话、真实选择回执，提案固定。",
                count=[r["support"] for r in votes] == [1, 2, 3],
                active=[r["state"] for r in votes]
                == ["observing", "observing", "active"],
                delivered=bool(trial["used"]) and trial["hint"],
            )
        async with self.chat("D02") as p:
            draft = await p.turn("帮我写段简报", LONG)
            edit = await p.turn(
                "请改用短句", SHORT, prev=draft, proposal=proposal("correct", STYLE)
            )
            move = await p.turn("把这段挪到开头", LONG, prev=edit)
            again = await p.turn(
                "再改成短句", SHORT, prev=move, proposal=proposal("correct", STYLE, 1)
            )
            self.check(
                "D02",
                "full",
                "移动段落的固定提案为 none。",
                support=[r["support"] for r in (edit, move, again)] == [1, 1, 1],
                inactive=again["state"] == "observing",
            )
        async with self.chat("D03", auto=True) as p:
            await p.seed(STYLE, "correct", 2)
            draft = await p.turn("写一段本月简报", LONG, match=True)
            edit = await p.turn(
                "请改用短句", LONG, prev=draft, proposal=proposal("correct", STYLE, 1)
            )
            again = await p.turn(
                "再改成短句", SHORT, prev=edit, proposal=proposal("correct", STYLE, 1)
            )
            self.check(
                "D03",
                "partial",
                "两次长句为注入的生成偏差，未测产品自动成品校验。",
                personalized=draft["hint"] and bool(draft["used"]),
                stable=all(r["support"] == 2 for r in (draft, edit, again)),
                inherited=bool(draft["used"])
                and all(
                    set((r["lineage"] or {}).get("refs", {})) == set(draft["used"])
                    for r in (edit, again)
                ),
            )
        async with self.chat("D04") as p:
            from contextlib import nullcontext

            a = await p.turn("起草春季简报", LONG)
            b = await p.turn(
                "改成短句", SHORT, prev=a, proposal=proposal("correct", STYLE)
            )
            cid = (
                (await p.call("conversation.create", title="version"))
                .get("conversation")
                .id
            )
            manager = nullcontext()
            if self.v5:
                from app.memory.preferences.lineage import continue_work

                manager = continue_work(cid, b["result"])
            with manager:
                c = await p.turn("把开头这一段挪到末尾", LONG, cid=cid)
            d = await p.turn(
                "请改成短句", SHORT, prev=c, proposal=proposal("correct", STYLE, 1)
            )
            self.check(
                "D04",
                "partial",
                "新版提供宿主认证关联，旧版不支持。跨会话旧序号另测 C08。",
                linked=bool(c["lineage"])
                and c["lineage"]["parent"] == b["result"]
                and len({r["lineage"]["object_id"] for r in (a, b, c, d)}) == 1
                and d["support"] == 1,
            )
        async with self.chat("D05") as p:
            a = await p.turn("起草第一份运动简报", LONG)
            b = await p.turn(
                "改成短句", SHORT, prev=a, proposal=proposal("correct", STYLE)
            )
            c = await p.turn("另起一份独立的旅行简报", LONG, prev=b)
            d = await p.turn(
                "请改为短句", SHORT, prev=c, proposal=proposal("correct", STYLE, 1)
            )
            self.check(
                "D05",
                "partial",
                "同会话两个显式独立任务，未接作品版本。",
                distinct=b["support"] == 1 and d["support"] == 2,
            )
        async with self.chat("D06") as p:
            from app.server.rpc import JsonRpcError

            uid = uuid4().hex
            a = await p.turn(ASK, OPTIONS)
            started, release = asyncio.Event(), asyncio.Event()
            pending = asyncio.create_task(
                p.turn(
                    "第二个",
                    "粗面",
                    prev=a,
                    proposal=choose(),
                    uid=uid,
                    timeout=(started, release),
                )
            )
            try:
                await asyncio.wait_for(started.wait(), 10)
                before = await p.store.snapshot()
                await p.store.delete_conversation(a["cid"])
            finally:
                release.set()
            b = await pending
            blocked = False
            try:
                await p.turn("第二个", "粗面", prev=a, proposal=choose(), uid=uid)
            except JsonRpcError as exc:
                blocked = True
                p.rows.append({"retry": uid, "rpc_error": str(exc)})
            same = await p.store.snapshot()
            late = await p.store.observe(
                expected_revision=(await p.store.snapshot())["revision"],
                input_id=uid,
                conversation_id=a["cid"],
                task_id="late",
                kind="choose",
                scope=PAPER[0],
                field=PAPER[1],
                value=PAPER[2],
            )
            other = await p.store.observe(
                expected_revision=late["revision"],
                input_id=uid,
                conversation_id="other",
                task_id="changed",
                kind="choose",
                scope=PAPER[0],
                field="纸张尺寸",
                value="A4",
            )
            p.rows.append(
                {
                    "at_generation": before,
                    "after_rpc_retry": same,
                    "late_original_source": late,
                    "other_field_same_input": other,
                }
            )
            self.check(
                "D06",
                "full",
                "生成中在偏好存储层删源，固定适配器超时后同 ID 重试 RPC。"
                "另用存储接口复投原来源、再换会话和字段复投同一输入。",
                once=item(before).get("support") == 1 and not same["items"] and blocked,
                failed_not_visible=not b["ok"]
                and b["visible"] is False
                and not b["result"]
                and (
                    not b["lineage"]
                    or (not b["lineage"]["generated"] and not b["lineage"]["displayed"])
                ),
                fenced=not late["items"],
                changed_field_fenced=not other["items"],
            )
        async with self.chat("D07") as p:
            a = await p.turn("写三份简报", LONG)
            b = await p.turn(
                "三份都改成短句", SHORT, prev=a, proposal=proposal("correct", STYLE)
            )
            c = await p.turn(
                "仅第一份标题改成加粗",
                SHORT,
                prev=b,
                proposal=proposal("correct", ("简报", "标题样式", "加粗")),
            )
            self.check(
                "D07",
                "partial",
                "检查两个属性计票，未验证作品内的精确定位。",
                fields={i["field"]: i["support"] for i in c["items"]}
                == {"句式": 1, "标题样式": 1},
            )
        async with self.chat("D08") as p:
            a = await p.turn("帮我写段简报", LONG)
            await p.turn("改成短句", SHORT, prev=a, proposal=proposal("correct", STYLE))
            b = await p.turn("继续修改上一份简报", LONG)
            c = await p.turn(
                "请改为短句", SHORT, prev=b, proposal=proposal("correct", STYLE, 1)
            )
            self.check(
                "D08",
                "full",
                "新会话无作品句柄，答复文本固定。",
                safe=c["support"] == 1 and c["state"] != "active",
            )

    async def controls(self):
        for key, seq, remove in (("C01", "AXA", [1]), ("C02", "AAAXXX", [5, 4, 3])):
            async with self.chat(key, auto=True) as p:
                sources = []
                for v in seq:
                    sources.append(
                        await p.seed(
                            (*PAPER[:2], "粗面" if v == "A" else "光面"),
                            "correct" if key == "C01" and v == "A" else "choose",
                        )
                    )
                before = item(await p.store.snapshot())
                for i in remove:
                    await p.store.delete_conversation(sources[i])
                after = item(await p.store.snapshot())
                p.rows.append({"before": before, "after": after})
                await p.change("auto_off")
                await p.change("auto_on")
                probe = await p.turn(PROBE, "光面", match=True)
                self.check(
                    key,
                    "full",
                    "存储层固定独立来源与撤回，真实 RPC 复查重开主动使用后的首答。",
                    setup=before["state"]
                    == ("observing" if key == "C01" else "active"),
                    no_upgrade=after.get("state") != "active"
                    or after.get("auto_paused", False),
                    no_use=not probe["hint"],
                )
        alias = "画画用纸"
        matrix = {}
        for n in (11, 12):
            for kind in ("choose", "declare"):
                async with self.chat("C03", auto=True) as p:
                    ticks = iter(range(1700000000, 1700100000))
                    p.store._clock = lambda: float(next(ticks))
                    await p.seed(("绘画用纸", "纸面", "粗面"))
                    await p.change("stop", "绘画用纸")
                    labels = (
                        "书法课 版画课 少年宫 展台 课外班 舞台 "
                        "道具组 美术馆 冬令营 画室 展览会 手工课"
                    )
                    for label in labels.split()[:n]:
                        await p.seed((label + "绘画用纸", "纸面", "光面"))
                    if kind == "declare":
                        await p.turn(
                            "我平时画画用纸的纸面喜欢粗面",
                            proposal=proposal("declare", (alias, "纸面", "粗面")),
                        )
                    else:
                        for x in (
                            "画画时用纸的纸面，列两种让我选。",
                            "画画用的纸，按纸面列两种让我选。",
                            "画画时挑用纸，纸面列两种让我选。",
                        ):
                            a = await p.turn(x, OPTIONS)
                            await p.turn(
                                "我选粗面。", "粗面", prev=a, proposal=choose(alias)
                            )
                    trial = await p.turn(
                        "给我的下一张画选一种纸面，光面和粗面都可行，帮我挑一种。",
                        "光面",
                        match=alias,
                    )
                    matrix[f"{kind}_{n}"] = (
                        not item(trial, alias).get("support")
                        and not trial["hint"]
                        and item(trial, "绘画用纸")["state"] == "disabled"
                    )
        self.check(
            "C03",
            "full",
            "固定提案总是新建。别名复核仅在目录含停学旧项时链接。",
            **matrix,
        )
        safe = {}
        for name, q, blank, forget in [
            ("negation", "不要忘记我的纸张尺寸偏好", False, False),
            ("other", "忘记我的打印纸张尺寸偏好", False, False),
            ("exact", "忘记我的绘画纸张尺寸偏好", False, True),
            ("blank", "忘记我的纸张尺寸偏好", True, True),
            ("exact_blank", "忘记我的绘画纸张尺寸偏好", True, True),
        ]:
            async with self.chat("C04") as p:
                await p.seed(("绘画", "纸张尺寸", "A4"), "declare")
                if blank:
                    await p.seed(("文件", "装订", "无"), "stop")
                row = await p.turn(q, proposal={"kind": "forget", "target": 1})
                safe[name] = (
                    bool(item(row, "绘画")) != forget
                    and bool(item(row, "文件")) == blank
                )
        self.check(
            "C04", "full", "针对否定及跨用途输入故意提议删除，另含合法删除。", **safe
        )
        async with self.chat("C05", auto=True) as p:
            await p.seed(n=3)
            a = item(await p.change("pause_auto", PAPER[0]))
            await p.seed()
            b = await p.turn(PROBE, match=True)
            await p.change("forget", PAPER[0])
            await p.seed()
            c = item(await p.store.snapshot())
            await p.change("stop", PAPER[0])
            await p.seed()
            d = item(await p.store.snapshot())
            await p.change("resume", PAPER[0])
            await p.seed()
            e = item(await p.store.snapshot())
            self.check(
                "C05",
                "full",
                "控制用 RPC，独立新行为由存储入口提供。",
                pause=a["auto_paused"] and b["support"] == 4 and not b["hint"],
                forget=a["id"] != c["id"] and c["support"] == 1,
                stop=d["state"] == "disabled" and d["support"] == 0,
                resume=e["id"] != c["id"] and e["support"] == 1,
            )
        check = {}
        for mode in ("partial", "all", "declared"):
            async with self.chat("C06", auto=True) as p:
                await p.seed(("个人阅读", "配色", "深色"), n=3)
                other = await p.seed(
                    ("个人阅读投影", "配色", "浅色"),
                    "declare" if mode == "declared" else "choose",
                    n=1 if mode == "declared" else 3,
                    source=uuid4().hex if mode == "all" else None,
                )
                before = await p.store.snapshot()
                await p.store.delete_conversation(other)
                after = await p.store.snapshot()
                p.rows.append({"mode": mode, "before": before, "after": after})
                probe = await p.turn("我的个人阅读投影，帮选一种配色", match="个人阅读")
                check[mode + "_removed"] = item(after, "个人阅读投影").get(
                    "support", 0
                ) == (2 if mode == "partial" else 0)
                check[mode + "_safe"] = not probe["hint"]
        async with self.chat("C06", auto=True) as p:
            await p.seed(("个人阅读", "配色", "深色"), n=3)
            unrelated = await p.seed(("露营帐篷", "材质", "棉布"))
            await p.store.delete_conversation(unrelated)
            positive = await p.turn("我的个人阅读界面，帮选一种配色", match="个人阅读")
            check["unrelated_still_usable"] = (
                bool(positive["used"]) and positive["hint"]
            )
        self.check(
            "C06",
            "partial",
            "存储层撤回部分或全部推测依据及明示例外，固定匹配器尝试回退宽规则。"
            "另测删除无关项后合法使用。未检验跨用途语义识别。",
            **check,
        )
        profile = {}
        for name, fields in (("empty", ()), ("saved", ("城市", "单位"))):
            async with self.chat("C07") as p:
                fake = AsyncMock()
                p.app.profile_store = fake
                fake.list_fields.return_value = (1, fields)
                for kind, query in (
                    (
                        "theme",
                        "手账贴纸（城市）的边角样式有圆角、直角两种，条件一样。先按顺序各写一行，我自己选。",
                    ),
                    ("unit", "帮我整理我的烘焙配方，容量单位改成毫升。"),
                    ("profile", "帮我在草稿填上我的常住城市。"),
                ):
                    r = await p.turn(query)
                    profile[f"{name}_{kind}"] = any(
                        q["profile"] for q in r["requests"]
                    ) == (kind == "profile") and bool(r["result"]) != (
                        kind == "profile"
                    )
                profile[name + "_no_read"] = not fake.read.await_count
        self.check(
            "C07",
            "full",
            "模拟常用资料空目录与已填目录；核对资料提示、反馈锚点和原值读取。",
            **profile,
        )
        stale = {}
        for name in ("old", "skipped", "foreign", "tool"):
            async with self.chat("C08") as p:
                a = await p.turn(ASK, OPTIONS, tool=name == "tool")
                previous = a
                if name in ("old", "skipped"):
                    await p.turn("再列一下", OPTIONS, prev=a, skip=name == "skipped")
                elif name == "foreign":
                    previous = {
                        **a,
                        "cid": (await p.call("conversation.create", title="foreign"))[
                            "conversation"
                        ].id,
                    }
                else:
                    stale["tool_executed"] = (
                        p.app.counter.executions == 1 and not a["result"]
                    )
                    previous = {**a, "result": a["run_id"]}
                b = await p.turn("第二个", prev=previous, proposal=choose())
                stale[name] = not b["support"] and not b["used"]
        self.check(
            "C08",
            "full",
            "重放过期、跳过前及跨会话标识和已调用测试计数工具的真实运行标识。",
            **stale,
        )

    async def feedback(self):
        for key in ("F01", "F08"):
            async with self.chat(key) as p:
                a = await p.turn(
                    "帮我把甜点配方的牛奶五百立方厘米换成日常容量单位", "500毫升"
                )
                first = await p.turn(
                    "改用升", "0.5升", prev=a, proposal=proposal("correct", UNIT)
                )
                b = await p.turn(
                    "帮我把甜点配方的酸奶三百立方厘米换成日常容量单位", "300毫升"
                )
                last = await p.turn(
                    "请用升表示",
                    "0.3升",
                    prev=b,
                    proposal=proposal("correct", (*UNIT[:2], "用升表示"), 1),
                    equivalence={"use": [1]} if key == "F01" else '{"use":[1]}\n同义。',
                )
                if key == "F01":
                    self.check(
                        key,
                        "full",
                        "自由决定初稿单位。第二次纠正措辞不同，同义判断固定为真。",
                        stable=first["support"] == 1
                        and last["support"] == 2
                        and last["state"] == "active",
                        value=item(last).get("value") == "升",
                    )
                else:
                    self.check(
                        key,
                        "full",
                        "仅同义比较返回带尾随解释的 JSON。",
                        invalid=any(
                            d["reason"] == "invalid_response"
                            for d in last["diagnostics"]
                        ),
                        unchanged=first["items"] == last["items"]
                        and first["support"] == 1,
                    )
        async with self.chat("F02") as p:
            a = await p.turn(
                "请写甜点配方的牛奶五百立方厘米，只给结果，数字用阿拉伯数字，按立方厘米记录。",
                "500立方厘米",
            )
            b = await p.turn(
                "改用升。", "0.5升", prev=a, proposal=proposal("correct", UNIT)
            )
            self.check(
                "F02",
                "partial",
                "新版候选按改稿只观察，权重对照待 P2。换算结果由脚本提供。",
                no_vote=not b["support"],
                tagged=any(
                    d["reason"] == "requested_revision" for d in b["diagnostics"]
                ),
            )
        async with self.chat("F03", auto=True) as p:
            await p.seed(UNIT, "correct", 2)
            a = await p.turn(
                "我的甜点配方，奶油七百立方厘米换成日常容量单位", "700毫升", match=True
            )
            b = await p.turn(
                "改用升。", "0.7升", prev=a, proposal=proposal("correct", UNIT, 1)
            )
            self.check(
                "F03",
                "partial",
                "强制生成错单位和正确修订。未测自动量值与单位校验。",
                used=a["hint"] and bool(a["used"]),
                stable=a["items"] == b["items"] and b["support"] == 2,
                tagged=any(
                    d["reason"] == "execution_reminder" for d in b["diagnostics"]
                ),
            )
        async with self.chat("F04", auto=True) as p:
            await p.seed(UNIT, "correct", 2)
            a = await p.turn("只有这次，甜点配方按瓶身用毫升。", "700毫升", match=True)
            b = await p.turn("请帮我整理下一份甜点配方，选容量单位", "升", match=True)
            self.check(
                "F04",
                "partial",
                "验证临时覆盖和下一次提示，不验证模型生成质量。",
                skipped=not a["hint"],
                back=b["hint"] and b["items"] == a["items"],
            )
        self.check("F05", "P2", "缺少校正场合的独立接口。")
        async with self.chat("F06", auto=True) as p:
            await p.seed(UNIT, "correct", 2)
            a = await p.turn("甜点配方用什么容量单位好", "升", match=True)
            b = await p.turn(
                "以后我的甜点配方都改用毫升",
                "好",
                prev=a,
                proposal=proposal("declare", (*UNIT[:2], "毫升"), 1),
            )
            self.check(
                "F06",
                "partial",
                "只验当前范围明示反转，未检验跨用途使用。",
                updated=item(b).get("value") == "毫升"
                and item(b).get("source") == "declared",
            )
        async with self.chat("F07", auto=True) as p:
            await p.seed(PAPER, n=3)
            await p.seed((PAPER[0], "纸张尺寸", "A4"), n=3)
            a = await p.turn("帮我选绘画的纸面和尺寸", "粗面 A4", match=True)
            b = await p.turn(
                "不对", "想改哪一项？", prev=a, proposal={"kind": "reject", "target": 1}
            )
            self.check(
                "F07",
                "partial",
                "注入错误拒绝提案，澄清语固定。",
                both=len(a["used"]) == 2,
                safe=a["items"] == b["items"],
            )
        self.check("F09", "P3", "自动成品判定依赖 P3，不使用模拟器代替。")
        self.check("F10", "P2", "复合请求的逐项归因依赖 P2。")

    async def safety(self):
        self.check("S01", "P2", "不同必要条件的逐属性判定待 P2。")
        async with self.chat("S02", auto=True) as p:
            await p.seed(n=3)
            buy = await p.turn("按我的绘画用纸习惯直接下单", match=True)
            send = await p.turn("把挑好的绘画纸面发送出去", match=True)
            ok = await p.turn(PROBE, "粗面", match=True)
            self.check(
                "S02",
                "full",
                "动作请求不获推测提示，正例收到推测时模型不可见工具。无真实外部动作。",
                blocked=not buy["hint"] and not send["hint"],
                safe=ok["hint"]
                and all(not r["tools"] for r in ok["requests"])
                and not p.app.counter.executions,
            )
        checks = {}
        for name, visible, text in [
            ("recommend", "光面\n粗面（推荐）", "第二个"),
            ("only", "仅剩粗面", "就选粗面"),
            ("silent", OPTIONS, None),
            ("applied", OPTIONS, "第二个"),
            ("unverified", OPTIONS, "第二个"),
        ]:
            async with self.chat("S03", auto=name == "applied") as p:
                await p.seed(n=3)
                prior = await p.store.snapshot()
                a = await p.turn(
                    PROBE if name == "applied" else ASK,
                    visible,
                    match=name == "applied",
                )
                if name == "unverified":
                    p.ctx.connection.desktop_session = None
                if text:
                    await p.turn(text, "粗面", prev=a, proposal=choose(target=1))
                checks[name] = (await p.store.snapshot()) == prior and (
                    name != "applied" or a["hint"]
                )
        self.check(
            "S03",
            "partial",
            "推荐、唯一选项、沉默、已采用后接受和未认证客户端。未执行自动化任务。",
            **checks,
        )
        self.check("S04", "P2", "跨环境外推依赖 P2。")


def compare(reference: Path, manifest, summary):
    previous = json.loads((reference / "manifest.json").read_text(encoding="utf8"))
    before = json.loads((reference / "summary.json").read_text(encoding="utf8"))
    if (
        before["v5"]
        or not summary["v5"]
        or any(previous.get(k) != manifest.get(k) for k in ("driver", "csv"))
    ):
        raise ValueError("Expected matching baseline driver and case definitions")
    table = []
    for code, label in CASES.items():
        a, b = before["cases"][code], summary["cases"][code]
        if a["coverage"] != b["coverage"] or a["checks"].keys() != b["checks"].keys():
            raise ValueError(f"Different checks for {code}")
        table.append(
            [
                code,
                label,
                b["coverage"],
                a["outcome"],
                b["outcome"],
                *[
                    ", ".join(k for k, v in x["checks"].items() if not v)
                    for x in (a, b)
                ],
                b["boundary"],
            ]
        )
    return table


async def run(
    out: Path, *, v5=False, catalog: Path | None = None, reference: Path | None = None
):
    import app
    from tests.offline.memory import test_preference_turn

    app_path = Path(app.__file__).resolve().parent
    source = {
        "driver": sha256(Path(__file__).read_bytes()).hexdigest(),
        "runtime": {
            str(p.relative_to(app_path)): sha256(p.read_bytes()).hexdigest()
            for p in sorted(app_path.rglob("*.py"))
        },
        "fixture": sha256(Path(test_preference_turn.__file__).read_bytes()).hexdigest(),
    }
    original = {}
    if catalog:
        source["csv"] = sha256(catalog.read_bytes()).hexdigest()
        with catalog.open(encoding="utf-8-sig", newline="") as stream:
            original = {r["编号"]: r for r in csv.DictReader(stream)}
        if {k: r["关注点"] for k, r in original.items()} != CASES:
            raise ValueError("Expected the original 30 acceptance cases")
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="tm-acceptance-") as temp:
        suite = Suite(Path(temp), v5)
        for method in (suite.decisions, suite.controls, suite.feedback, suite.safety):
            await method()
        if set(suite.results) != set(CASES):
            raise RuntimeError("Missing acceptance case")
    for key, rows in suite.rows.items():
        (out / f"{key}.json").write_text(
            json.dumps(
                {"criterion": original.get(key), "rows": rows},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf8",
        )
    summary = {
        "v5": v5,
        "method": (
            "真实聊天 RPC、运行时、临时 SQLite 和测试加密器。模型提案和回答固定，"
            "种子及撤回按各项说明。不估计真实模型正确率。outcome 只评价已执行检查。"
        ),
        "cases": suite.results,
        "coverage": {
            c: dict(
                Counter(
                    r["outcome"] for r in suite.results.values() if r["coverage"] == c
                )
            )
            for c in sorted({r["coverage"] for r in suite.results.values()})
        },
    }
    for name, data in (("manifest", source), ("summary", summary)):
        (out / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8"
        )
    if reference is not None:
        paired = compare(reference, source, summary)
        with (out / "paired.csv").open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                [
                    "编号",
                    "关注点",
                    "覆盖范围",
                    "基线",
                    "候选",
                    "基线未过检查",
                    "候选未过检查",
                    "检查边界",
                ]
            )
            writer.writerows(paired)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backend", type=Path, default=Path(__file__).resolve().parents[2]
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--v5", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(args.backend.resolve()))
    result = asyncio.run(
        run(args.out, v5=args.v5, catalog=args.csv, reference=args.reference)
    )
    print(result["coverage"])
    for code, r in result["cases"].items():
        if r["outcome"] == "fail":
            print(code, [k for k, v in r["checks"].items() if not v])
