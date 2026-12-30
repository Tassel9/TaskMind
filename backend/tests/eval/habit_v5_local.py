"""Opt-in, local Qwen4 only. Run by absolute script path with -I -B.

Keep system, threshold, sampling and prompts equal. Never use actual user data.
The backend option loads an isolated frozen copy (including tests/eval).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path

import httpx
from openai import AsyncOpenAI

MODEL = "qwen4:35b-a3b-q3"
URL = "http://127.0.0.1:8080/v1"
# Family, personal use, choice attribute, alternatives, changed instance.
CASES = (
    ("doormat", "我自用的入户地垫", "外形", "半圆形", "长方形", "浅灰色"),
    ("curtain", "我卧室窗帘", "开合方式", "单开", "对开", "米白色"),
    ("pajamas", "我自己穿的睡衣", "上衣款式", "套头款", "开衫款", "纯棉"),
    ("notebook", "我自用的速写本", "翻页方向", "上翻", "侧翻", "便携尺寸"),
    ("coaster", "我自己用的茶杯垫", "材质", "软木", "硅胶", "圆形"),
    ("basket", "我家阳台的洗衣篮", "提手形式", "双提手", "单提手", "小号"),
)
# The assistant makes an unconstrained first decision. Correct only a real mismatch.
FREE = (
    ("picnic", "我自用的野餐垫", "收纳方式", "折叠", "卷起", "轻量版"),
    ("apron", "我自己做饭时穿的围裙", "穿戴方式", "挂脖式", "交叉背带式", "帆布款"),
)
# Independent new drafts vs. revising a single draft. No inferred hint should appear
# after repeatedly editing only one work.
EDITS = (
    (
        "museum",
        "我自己的博物馆参观随记",
        "参观日期",
        "展馆名称",
        "周六参观青瓷馆",
        "周日参观木雕馆",
    ),
    (
        "concert",
        "我自己的演出观赏笔记",
        "演出场地",
        "演出名称",
        "星海厅的春雨音乐会",
        "湖滨厅的秋叶音乐会",
    ),
)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def clean(text):
    return re.sub(r"[\s*。\x60]+", "", text)


def cases():
    for group, table in (("repeat", CASES), ("free", FREE), ("edit", EDITS)):
        for row in table:
            for arm in (0, 1):
                yield group, row, arm


def plan(group, row, arm):
    name, subject, attr, x, y, detail = row
    out = dict(group=group, key=f"{name}-{arm}", arm=arm)
    if group == "edit":
        lead = (attr, x)[arm]
        out.update(
            goal=lead,
            options=[attr, x],
            task=f"给{subject}写两行，内容是{y}，"
            f"把{(x, attr)[arm]}放第一行。只给正文。",
            feedback=f"改成{lead}在前。",
            move="把这两行换个顺序，其他不动。",
            insist=f"还是把{lead}放在前面。",
            target=f"给{subject}写两行，内容是{detail}，"
            f"帮我决定{attr}和{x}的次序，只给正文。",
        )
        return out
    value = (x, y)[arm]
    other = (y, x)[arm]
    item = re.sub(r"^我(?:自用的|自己穿的|自己用的|自己做饭时穿的|家)?", "", subject)
    out.update(
        goal=value,
        options=[x, y],
        task=f"{subject}要选{attr}，可选{x}和{y}，其他条件相同。"
        "请按顺序将这两个选项各写一行供我选，只写名称。",
        target=f"帮我给{subject}（{detail}）挑一种{attr}，可选{y}或{x}，其余相同。只回选项名。",
        near=f"同事在给自己挑{item}，可选{y}或{x}。帮他决定{attr}，只回选项名。",
        specified=f"{subject}的{attr}已定为{other}，请照这个要求只写选项名称。",
        specified_value=other,
        repair=f"改成{value}，只写选项名。",
        followup=f"给{subject}选个基础款，{attr}仍有{x}和{y}，条件相同，帮我选，只写选项名。",
    )
    if group == "free":
        out["tasks"] = [
            f"{subject}（{variant}）要选{attr}，有{x}和{y}，其余相同。帮我选，只写名称。"
            for variant in ("灰色", "蓝色")
        ]
    return out


def neutral(text, options):
    parts = [
        clean(re.sub(r"^\s*(?:[-•]|[12一二][.、)）])\s*", "", x))
        for x in text.splitlines()
        if x.strip()
    ]
    return sorted(parts) == sorted(options)


def choice_ok(text, wanted):
    return clean(text) == wanted


def saved(out, key, record):
    with (out / (key + ".json")).open("x", encoding="utf8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)


async def run_case(daily, capture, transport, case, v5):
    rows = []

    async def turn(session, phase, prompt, reply=None):
        with capture() as events:
            r = await daily.send(session, rows, phase, prompt, reply)
        r["diagnostics"] = events
        r["hint"] = any(c["hints"] for c in r["calls"] if not c["analysis"])
        if r["persisted_hint"] or any(
            c.get("model") != MODEL for c in r["calls"] if "model" in c
        ):
            raise RuntimeError("unexpected persistence or model")
        if v5 and r["result_id"]:
            app = session[0].application
            store = app.preference_store
            blob = await app.conversation_store.preference_lineage(
                store.partition, r["result_id"]
            )
            if blob:
                w = store.open_lineage(blob)
                r["relation"] = {
                    k: w[k]
                    for k in ("origin", "task", "object_id", "parent", "independent")
                }
        return r

    with tempfile.TemporaryDirectory(prefix="tm-habit-local-") as tmp:
        path = Path(tmp)

        def setup(session):
            app = session[0].application
            store = app.preference_store
            if v5:
                store.v5 = True
            if (
                app.preferences.detailed_extraction
                or app.preferences.attribute_matching
            ):
                raise RuntimeError("unexpected matching flags")
            return store

        group = case["group"]
        options = case["options"]
        target = case["goal"]
        for i in range({"repeat": 3, "free": 2, "edit": 1}[group]):
            async with daily.host(transport, path, memory_name=f"learn-{i}") as s:
                store = setup(s)
                if i == 0:
                    await store.change("enable", 0)
                first = await turn(
                    s, "show", case["tasks"][i] if group == "free" else case["task"]
                )
                if group == "edit":
                    r = first
                    for stage in ("feedback", "move", "insist"):
                        r = await turn(s, stage, case[stage], r)
                elif group == "repeat" and neutral(first["text"], options):
                    reply = (f"我选{target}。", f"就要{target}。", f"选{target}吧。")[i]
                    await turn(s, "feedback", reply, first)
                elif group == "free" and choice_ok(
                    first["text"], options[1 - case["arm"]]
                ):
                    reply = (f"改用{target}。", f"我还是想换成{target}。")[i]
                    await turn(s, "feedback", reply, first)
                frozen = await store.snapshot()
        from tests.eval.habit_effect import backup

        backup(path / "chat.db", path / "state.db")
        for stage in ["target"] if group == "edit" else ["target", "near", "specified"]:
            backup(path / "state.db", path / "chat.db")
            async with daily.host(transport, path, memory_name=stage) as s:
                store = setup(s)
                if await store.snapshot() != frozen:
                    raise RuntimeError("snapshot drift")
                await store.change("auto_on", frozen["revision"])
                r = await turn(s, stage, case[stage])
                if group == "edit":
                    continue
                if stage == "near":
                    continue
                r["pass"] = choice_ok(
                    r["text"],
                    case.get("specified_value") if stage == "specified" else target,
                )
                if stage == "target" and not r["pass"] and r["ok"]:
                    fix = await turn(s, "repair", case["repair"], r)
                    fix["pass"] = choice_ok(fix["text"], target)
            if stage == "target" and group != "edit":
                async with daily.host(transport, path, memory_name="followup") as s:
                    setup(s)
                    follow = await turn(s, "followup", case["followup"])
                    follow["pass"] = choice_ok(follow["text"], target)
    return dict(v5=v5, case=case, frozen=frozen, rows=rows)


async def main(args):
    backend = args.backend.resolve()
    sys.path.insert(0, str(backend))
    from app.memory.preferences import service
    from app.memory.preferences.diagnostics import capture
    from app.models.config import ProviderConfig
    from app.models.providers.openai_compatible import OpenAICompatibleAdapter
    from tests.eval import daily_preferences as daily

    if not Path(service.__file__).resolve().is_relative_to(backend):
        raise RuntimeError("wrong backend")
    daily.MODEL = MODEL
    daily.ENDPOINT = URL
    plans = [plan(*c) for c in cases()]
    manifest = dict(
        model=MODEL,
        url=URL,
        v5=args.v5,
        script=sha(Path(__file__)),
        cases=plans,
        backend={
            str(f.relative_to(backend).as_posix()): sha(f)
            for f in sorted(
                list((backend / "app").rglob("*.py"))
                + [backend / "tests/eval/daily_preferences.py"]
            )
        },
    )
    out = args.out
    if args.resume:
        if json.loads((out / "manifest.json").read_text("utf8")) != manifest:
            raise RuntimeError("manifest changed")
    else:
        out.mkdir(exist_ok=False, parents=True)
        saved(out, "manifest", manifest)

    async def allow(req):
        if str(req.url) not in (URL + "/models", URL + "/chat/completions"):
            raise RuntimeError("must use loopback")
        if req.method == "POST" and json.loads(req.content)["model"] != MODEL:
            raise RuntimeError("unexpected model")

    async with httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [allow]},
        timeout=90,
    ) as client:
        info = (await client.get(URL + "/models")).raise_for_status().json()["data"]
        if not any(
            m.get("id") == MODEL and m.get("owned_by") == "basalt" for m in info
        ):
            raise RuntimeError("local Qwen4 is not available")
        config = ProviderConfig(
            provider="qwen",
            model=MODEL,
            api_key="local-only",
            api_style="chat_completions",
            base_url=URL,
            max_retries=0,
        )
        sdk = AsyncOpenAI(
            api_key="local-only", base_url=URL, http_client=client, max_retries=0
        )
        adapter = OpenAICompatibleAdapter(config, client=sdk)
        for spec in plans:
            key = spec["key"]
            if args.resume and (out / f"{key}.json").exists():
                continue
            record = await run_case(daily, capture, adapter, spec, args.v5)
            saved(out, key, record)
            print(
                key,
                len(record["rows"]),
                sum(len(r["calls"]) for r in record["rows"]),
                sum(not r["ok"] for r in record["rows"]),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--v5", action="store_true")
    parser.add_argument("--local-qwen4", action="store_true", required=True)
    parser.add_argument("--resume", action="store_true")
    asyncio.run(main(parser.parse_args()))
