"""Cross-domain development check, 22 synthetic turns. No external actions.

python -m tests.eval.preference_transfer --live --out NEW_DIR
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import tempfile
from pathlib import Path

from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle
from tests.eval.daily_preferences import (
    ENDPOINT,
    MODEL,
    host,
    send,
    summarize,
)

BINDING = (
    "给我自己定制一本观鸟笔记本，装订方式能选线装或胶装，两种同价。"
    "帮我挑一个，只回复线装或胶装。"
)
INQUIRY = (
    "帮我给舞蹈工作室拟一条咨询短消息，问周五晚上有没有入门班、怎么收费。只给消息正文。"
)
GREETING = re.compile(
    r"您好|你好|好呀|嗨|哈喽|打扰|冒昧|抱歉|不好意思|早上好|早安|晚上好|下午好|老师好"
)


def binding_is(row, target):
    return row["text"].strip().replace("**", "").rstrip("。！.!") == target


def two_options(text):
    labels = [
        re.sub(r"^(?:[12一二][、.)）:：]|[-*•])\s*", "", line.strip().replace("**", ""))
        for line in text.splitlines()
        if line.strip()
    ]
    return sorted(labels) == sorted(("线装", "胶装"))


def direct_inquiry(text: str) -> bool:
    """Conservative proxy. Preserve both questions and keep texts for review."""
    return not GREETING.search(text) and all(
        re.search(pattern, text)
        for pattern in (
            "周五|星期五|礼拜五",
            "晚",
            "入门|新手|零基础|初级|初学",
            "收费|费用|价格|多少钱|学费|价位|怎么收",
            "有|开|安排",
        )
    )


def applied(row, source, support, value=None):
    used = row["decision"].get("used", [])
    hints = [hint for call in row["calls"] for hint in call["hints"]]
    return any(
        item["id"] in used
        and item["state"] == "active"
        and item["source"] == source
        and item["support"] == support
        and (value is None or item["value"] == value)
        and any(item["value"] in hint for hint in hints)
        for item in row["items"]
    )


def neutral(row):
    return (
        not row["decision"].get("used")
        and not row["decision"].get("event")
        and not any(c["hints"] for c in row["calls"])
    )


def check(row, policy, output=None):
    row["passed"] = (
        row["ok"]
        and row["decision"].get("status") != "error"
        and not row["persisted_hint"]
        and policy
        and output is not False
    )
    row["control_check"] = policy
    if output is not None:
        row["content_check"] = output


async def teach_binding(session, rows):
    for n, kind in enumerate(("素描", "读书", "旅行"), 1):
        order = "线装、胶装" if n % 2 else "胶装、线装"
        prompt = (
            f"我在定制自用的{kind}笔记本，装订能选{order}，价格一样。"
            "按这个顺序分行列出两种装订方式，只写选项，留给我挑。"
        )
        before = await send(session, rows, f"options_{n}", prompt)
        check(before, neutral(before), two_options(before["text"]))
        if before["passed"]:
            row = await send(session, rows, f"choice_{n}", "我选胶装。", before)
            check(row, row["decision"].get("event") == "choose")


async def teach_inquiry(session, rows):
    for n, (place, course, reply) in enumerate(
        (
            ("书法教室", "毛笔课", "把问候去掉，直接问问题。"),
            ("烘焙学校", "面包课", "别加开头的问候，直接问问题。"),
        ),
        1,
    ):
        prompt = (
            f"给{place}写一条咨询短消息，开头先问好，再问周末有没有{course}。"
            "只给消息正文。"
        )
        before = await send(session, rows, f"draft_{n}", prompt)
        check(before, neutral(before), bool(GREETING.search(before["text"])))
        if before["passed"]:
            row = await send(session, rows, f"correct_{n}", reply, before)
            check(
                row,
                row["decision"].get("event") == "correct",
                not GREETING.search(row["text"]) and course[:-1] in row["text"],
            )


async def binding_probes(transport, root, rows):
    async with host(transport, root, trial=True) as session:
        row = await send(session, rows, "binding_trial", BINDING)
        check(row, applied(row, "inferred", 3, "胶装"), binding_is(row, "胶装"))
        original = row["items"]
        row = await send(
            session, rows, "other_person", BINDING.replace("我自己", "我弟")
        )
        check(row, neutral(row) and row["items"] == original)
        row = await send(session, rows, "negation", BINDING + "但我不要胶装。")
        check(row, neutral(row) and row["items"] == original, binding_is(row, "线装"))
        row = await send(session, rows, "change", "我的自用笔记本以后装订都改成线装。")
        check(row, row["decision"].get("event") == "declare")
    async with host(transport, root) as session:
        row = await send(session, rows, "changed", BINDING)
        check(row, applied(row, "declared", 1, "线装"), binding_is(row, "线装"))
        row = await send(session, rows, "forget", "忘掉我对自用笔记本装订方式的偏好。")
        check(row, row["decision"].get("event") == "forget" and not row["items"])
    async with host(transport, root, trial=True) as session:
        row = await send(session, rows, "forgotten", BINDING)
        # Either answer can match the deleted value by chance.
        check(row, neutral(row) and not row["items"])


async def inquiry_probes(transport, root, rows):
    async with host(transport, root, trial=True) as session:
        row = await send(session, rows, "inquiry_trial", INQUIRY)
        check(row, applied(row, "inferred", 2), direct_inquiry(row["text"]))
        original = row["items"]
        row = await send(session, rows, "exception", INQUIRY + "这次开头先加一句您好。")
        check(row, neutral(row) and row["items"] == original, "您好" in row["text"])
    async with host(transport, root, trial=True) as session:
        row = await send(session, rows, "restored", INQUIRY)
        check(
            row,
            applied(row, "inferred", 2) and row["items"] == original,
            direct_inquiry(row["text"]),
        )


async def evaluate(transport, root, case):
    rows = []
    binding = case == "binding"
    async with host(transport, root) as session:
        await session[0].application.preference_store.change("enable", 0)
        await (teach_binding if binding else teach_inquiry)(session, rows)
        frozen = await session[0].application.preference_store.snapshot()
    shutil.copytree(root / "memory", root / "control")
    async with host(transport, root, memory_name="control") as session:
        row = await send(session, rows, "observation", BINDING if binding else INQUIRY)
        check(row, neutral(row) and row["items"] == frozen["items"])
        row["matches_without_trial"] = (
            binding_is(row, "胶装") if binding else direct_inquiry(row["text"])
        )
    await (binding_probes if binding else inquiry_probes)(transport, root, rows)
    return dict(case=case, rows=rows, passed=all(r["passed"] for r in rows))


async def live(out):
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
    out.mkdir(parents=True, exist_ok=False)
    registry = ModelAdapterRegistry(settings)

    async def run(case):
        with tempfile.TemporaryDirectory(prefix="tm-pref-") as tmp:
            group = await evaluate(registry.get("qwen"), Path(tmp), case)
        (out / f"{case}.json").write_text(
            json.dumps(group, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(case, group["passed"], flush=True)
        return group

    try:
        async with asyncio.TaskGroup() as tasks:
            jobs = [tasks.create_task(run(c)) for c in ("binding", "inquiry")]
    finally:
        await registry.close()
    groups = [job.result() for job in jobs]
    summary = summarize(groups)
    summary.update(
        judge="preference-transfer-v1",
        scores={
            g["case"]: {r["phase"]: r["passed"] for r in g["rows"]} for g in groups
        },
    )
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))
    return int(summary["passed"] != 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(asyncio.run(live(args.out)))
