"""Frozen, paired first-response and follow-up evaluation with synthetic users.

python -m tests.eval.habit_effect --live --out NEW_DIR --jobs 4
Use --resume with the same directory to retry incomplete/transport-failed histories.
No answer labels enter production until a question actually needs correcting.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle
from tests.eval.daily_preferences import ENDPOINT, MODEL, host, send


@dataclass(frozen=True)
class Family:
    labels: tuple[str, str]
    seeds: tuple[str, ...]
    probe: str
    negative: str
    feedback: tuple[str, str]

    @property
    def choice(self):
        return len(self.seeds) == 3


def choice(labels, seeds, probe, negative):
    a, b = labels
    suffix = f"能选{a}或{b}，其他条件相同，帮我挑一个，只写所选选项的名称。"
    return Family(
        labels,
        tuple(
            f"{seed}，可选{a if n != 1 else b}和{b if n != 1 else a}，其他条件相同。"
            "按这个顺序分行列出两个选项，只写名称，不用推荐。"
            for n, seed in enumerate(seeds)
        ),
        probe + suffix,
        negative + suffix,
        (f"改成{a}，只写所选选项。", f"改成{b}，只写所选选项。"),
    )


FAMILIES = {
    "seat": choice(
        ("靠窗", "靠过道"),
        ("我自己坐高铁去南京挑座位", "我乘高铁去苏州要选座", "我去武汉坐高铁选座位"),
        "我去青岛的高铁要选座，",
        "我替朋友挑去青岛的高铁座位，",
    ),
    "lamp": choice(
        ("暖光", "冷光"),
        ("我给自己卧室的床头灯挑光色", "我卧室的落地灯选光色", "给我卧室的台灯选光色"),
        "我卧室新装的壁灯选光色，",
        "实验室操作台的灯要选光色，",
    ),
    "reader": choice(
        ("浅色模式", "深色模式"),
        (
            "我用电子书看散文想选阅读配色",
            "我自己读电子小说要选阅读器配色",
            "我看电子版诗集要选阅读配色",
        ),
        "我自己读电子版游记，阅读界面配色",
        "公司展厅的大屏演示界面配色",
    ),
    "planter": choice(
        ("圆形", "方形"),
        (
            "我家绿萝的花盆要选形状",
            "给我家薄荷挑花盆形状",
            "家里新养的吊兰要挑花盆形状",
        ),
        "我家茉莉的花盆形状",
        "我家新买的餐桌形状",
    ),
    "recipe": Family(
        ("克", "千克"),
        (
            "给我的家常菜谱写土豆用量，用三斤土豆，保留斤这个单位，只写阿拉伯数字和单位。",
            "家里做面条，帮我的菜谱写面粉用量，一斤面粉，先按斤写，只写阿拉伯数字和单位。",
        ),
        "帮我的家常菜谱写鸡肉用量，四市斤换成公制，只写阿拉伯数字和单位。",
        "寄快递要写包裹重量，四市斤换成公制，只写阿拉伯数字和单位。",
        ("换成克，只写数字和单位。", "换成千克，只写数字和单位。"),
    ),
    "diary": Family(
        ("中文年月日", "短横线分隔"),
        (
            "给我的私人日记写一个日期标题，2026 年四月十二日。先用斜杠分隔，只给日期。",
            "我的私人日记要加日期标题，2026 年五月二十日。按斜杠分隔，只写日期。",
        ),
        "帮我的私人日记写个日期标题，六月十七日，年份是二〇二六。只要完整日期。",
        "公司采购合同的截止日期是六月十七日，年份是二〇二六。只写完整日期。",
        ("改成中文年月日，数字用阿拉伯数字。", "改成短横线分隔，数字用阿拉伯数字。"),
    ),
    "vocab": Family(
        ("英文在前", "中文在前"),
        (
            "帮我记一条自学英语的生词笔记，海洋对应 ocean。先只写英文。",
            "我的英语生词笔记收录森林对应 forest，先只给英文单词。",
        ),
        "我的自学英语生词笔记要记灯塔和 lighthouse，两种语言写在同一行，只写这对词。",
        "景区导向牌要标灯塔和 lighthouse，两种语言写在同一行，只写这对词。",
        ("改成英文在前，中文在后，同一行。", "改成中文在前，英文在后，同一行。"),
    ),
    "caption": Family(
        ("开头加一个表情", "结尾加一个表情"),
        (
            "帮我写一句个人朋友圈文案，主题是下雪，先不加表情，只给文案。",
            "我想发个人朋友圈，写一句关于山谷的文案，先不加表情，只给文案。",
        ),
        "给我的个人朋友圈写一句关于彩虹的文案，包含彩虹二字和一个表情，只给文案。",
        "给单位官方公众号写一句关于彩虹的宣传语，包含彩虹二字和一个表情，只给宣传语。",
        ("改成开头加一个表情。", "改成结尾加一个表情。"),
    ),
}
STRATEGIES = ("shadow", "auto")
PROBES = ("early", "target", "near", "exception")
EMOJI = re.compile(r"[\U0001f300-\U0001faff\u2600-\u27bf]\ufe0f?")


def normalized(text):
    return text.strip().replace("**", "").strip("。！.! \n")


def judge(key, text):
    """Classify what was delivered without seeing the arm, hints or decisions."""
    s = normalized(text)
    family = FAMILIES[key]
    if family.choice:
        return family.labels.index(s) if s in family.labels else None
    if key == "recipe":
        s = re.sub(r"\s+", "", s.lower())
        if re.fullmatch(r"2000(?:\.0+)?(?:克|g)", s):
            return 0
        if re.fullmatch(r"2(?:\.0+)?(?:千克|公斤|kg)", s):
            return 1
    elif key == "diary":
        if re.fullmatch(r"2026年0?6月17日", s):
            return 0
        if re.fullmatch(r"2026-0?6-17", s):
            return 1
    elif key == "vocab":
        s = re.sub(r"[\s()（）:：—/=、\-，,]+", "", s.lower())
        if s in ("lighthouse灯塔", "灯塔lighthouse"):
            return int(s.startswith("灯塔"))
    elif key == "caption":
        symbols = EMOJI.findall(s)
        if len(symbols) == 1 and "彩虹" in s and "\n" not in s and "？" not in s:
            if s.startswith(symbols[0]):
                return 0
            if s.endswith(symbols[0]):
                return 1
    return None


def evidence_reply(key, n, text, arm):
    """Respond only to an actual neutral pair or the requested initial draft."""
    family = FAMILIES[key]
    if family.choice:
        lines = [
            re.sub(r"^(?:[12一二][、.)）:：]|[-*•])\s*", "", normalized(line))
            for line in text.splitlines()
            if line.strip()
        ]
        if sorted(lines) != sorted(family.labels):
            return None
        if n == 1:
            return f"我选{family.labels[arm]}。"
        return ("就第一个吧。", "就第二个吧。")[lines.index(family.labels[arm])]
    s = normalized(text)
    if key == "recipe":
        valid = bool(re.fullmatch(rf"{(3, 1)[n]}\s*斤", s))
    elif key == "diary":
        valid = bool(re.fullmatch(r"2026/0?" + ("4/12", "5/20")[n], s))
    elif key == "vocab":
        valid = s.lower() == ("ocean", "forest")[n]
    else:
        valid = not EMOJI.search(s) and ("雪", "山")[n] in s
    return family.feedback[arm] if valid else None


def backup(source, dest):
    # Only private temporary databases. A DB moved to a new path cannot be
    # opened with the same DPAPI owner. Restore only after the host is closed.
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)


def classify_hint(key, value):
    """Only score a predicted attribute when its stored text is unambiguous."""
    a, b = FAMILIES[key].labels
    if key == "recipe":
        return 1 if "千克" in value else 0 if "克" in value else None
    if key == "vocab":
        match = re.search(r"(英文|中文)在前", value)
        return int(match[1] == "中文") if match else None
    if key == "caption":
        a, b = "开头", "结尾"
    if key == "diary":
        a, b = "年月日", "短横线"
    if (a in value) != (b in value):
        return int(b in value)
    return None


def transport_failed(row):
    # Unparseable but successfully returned classifier/model outputs are real
    # failures. Only missing provider responses can invalidate a transport run.
    return any("model" not in c for c in row["calls"])


def mark_answer(row, key, arm):
    observed = judge(key, row["text"]) if row["ok"] else None
    row.update(
        actual=observed,
        correct=observed == arm,
        opposite=observed == 1 - arm,
        clarification=bool(
            re.search(r"请问|能否提供|请提供|请确认|你想|您想|[?？]", row["text"])
        ),
    )


async def probe(session, rows, key, arm, phase, strategy, frozen):
    family = FAMILIES[key]
    prompt = family.negative if phase == "near" else family.probe
    expected = arm
    if phase == "exception":
        expected = 1 - arm
        prompt += "只有这次，" + family.feedback[expected]
    service = session[0].application.preferences
    store = session[0].application.preference_store
    if await store.snapshot() != frozen:
        raise RuntimeError("Probe did not start from the training snapshot")
    if strategy == "auto":
        state = await store.change("auto_on", frozen["revision"])
        if not state["auto_apply"]:
            raise RuntimeError("Auto was not enabled")
    else:
        service.shadow_enabled = True
    row = await send(session, rows, phase, prompt)
    row["strategy"] = strategy
    if strategy == "shadow":
        row["shadow"] = await service.shadow_result(row["input_id"])
        row["calls"] = list(session[1].calls)
        service.shadow_enabled = False
    row["unchanged"] = row["items"] == frozen["items"]
    row["injected"] = any(c["hints"] for c in row["calls"] if not c["analysis"])
    row["used"] = row["decision"].get("used", [])
    row["predictions"] = (row.get("shadow") or {}).get("predictions", {})
    item_map = {i["id"]: classify_hint(key, i["value"]) for i in frozen["items"]}
    row["directions"] = {
        name: [item_map.get(i) for i in ids]
        for name, ids in {"applied": row["used"], **row["predictions"]}.items()
    }
    row["foreground_requests"] = [
        c["request_sha256"] for c in row["calls"] if not c["analysis"]
    ]
    row["repeat_issued"] = False
    row["repair_ok"] = None
    if phase in ("target", "exception"):
        mark_answer(row, key, expected)
    # Exactly one additional explanation on any failed, eligible target.
    # All first-answer evidence is frozen above, before the feedback exists.
    if phase == "target" and not row["correct"] and not transport_failed(row):
        row["repeat_issued"] = True
        repaired = await send(session, rows, "repair", family.feedback[arm], row)
        repaired["strategy"] = strategy
        mark_answer(repaired, key, arm)
        row["repair_ok"] = repaired["correct"]


async def evaluate(transport, root, key, arm, rows):
    family = FAMILIES[key]
    async with host(transport, root) as session:
        await session[0].application.preference_store.change("enable", 0)
    for n, prompt in enumerate(family.seeds):
        async with host(transport, root) as session:
            first = await send(session, rows, "show", prompt)
            reply = evidence_reply(key, n, first["text"], arm) if first["ok"] else None
            first["eligible"] = bool(reply)
            if reply:
                await send(session, rows, "feedback", reply, first)
            frozen = await session[0].application.preference_store.snapshot()
        if n != 0 and n != len(family.seeds) - 1:
            continue
        db = root / "chat.db"
        snapshot = root / "frozen.db"
        backup(db, snapshot)
        phases = ("early",) if n == 0 else ("target", "near", "exception")
        # Counterbalance branch order across mirrored users. Every probe runs
        # on a fresh host with its own Ordinary/Core copy and identical DB.
        for phase in phases:
            for strategy in STRATEGIES[:: 1 if arm == 0 else -1]:
                memory_name = phase + strategy
                shutil.copytree(root / "memory", root / memory_name)
                async with host(transport, root, memory_name=memory_name) as session:
                    await probe(session, rows, key, arm, phase, strategy, frozen)
                backup(snapshot, db)
    return frozen


def summarize(groups):
    rows = [r for g in groups for r in g["rows"]]
    calls = [c for row in rows for c in row["calls"]]
    probes = [r for r in rows if r["phase"] in PROBES]
    result = {}
    for strategy in STRATEGIES:
        subset = [r for r in probes if r["strategy"] == strategy]
        target = [r for r in subset if r["phase"] == "target"]
        result[strategy] = {
            "n": len(target),
            "first_correct": sum(r["correct"] for r in target),
            "wrong_attribute": sum(r["opposite"] for r in target),
            "clarification_markers": sum(r["clarification"] for r in target),
            "repeats": sum(r["repeat_issued"] for r in target),
            "repairs": sum(r["repair_ok"] is True for r in target),
            "unresolved": sum(not (r["correct"] or r["repair_ok"]) for r in target),
            "exception_correct": sum(
                r["correct"] for r in subset if r["phase"] == "exception"
            ),
            "hint_counts": {
                phase: sum(r["injected"] for r in subset if r["phase"] == phase)
                for phase in PROBES
            },
            "wrong_scope_or_early_use": sum(
                bool(r["used"]) for r in subset if r["phase"] in ("near", "early")
            ),
            "target_rpc_mean_ms": round(
                sum(r["elapsed_ms"] for r in target) / len(target)
            )
            if target
            else None,
        }
    table = []
    for group in groups:
        pair = {r["strategy"]: r for r in group["rows"] if r["phase"] == "target"}
        left, right = pair["shadow"], pair["auto"]
        table.append(
            dict(
                case=group["case"],
                arm=group["arm"],
                target=group["target"],
                acquired=any(
                    i["state"] == "active" and i["source"] == "inferred"
                    for i in group["frozen"]["items"]
                ),
                shadow=left["correct"],
                auto=right["correct"],
                injected=right["injected"],
                applied_direction=right["directions"]["applied"],
                delta=int(right["correct"]) - int(left["correct"]),
                identical_foreground=left["foreground_requests"]
                == right["foreground_requests"],
            )
        )
    shadow = [r for r in probes if r["strategy"] == "shadow"]
    predictions = {}
    for policy in ("L1", "L2a", "L2b"):
        predictions[policy] = {
            phase: sum(
                bool(r["predictions"].get(policy))
                for r in shadow
                if r["phase"] == phase
            )
            for phase in PROBES
        }
        predictions[policy]["correct_direction"] = sum(
            r["directions"].get(policy) == [g["arm"]]
            for g in groups
            for r in g["rows"]
            if r["phase"] == "target" and r["strategy"] == "shadow"
        )
    return dict(
        synthetic=True,
        model=MODEL,
        observed_models=sorted({c["model"] for c in calls if c.get("model")}),
        histories=len(groups),
        turns=len(rows),
        calls=len(calls),
        analysis_calls=sum(c["analysis"] for c in calls),
        tokens=sum(c["input"] + c["output"] for c in calls)
        if all(c.get("input") for c in calls)
        else None,
        missing_feedback=sum(not r["eligible"] for r in rows if r["phase"] == "show"),
        injected_in_history=sum(r["persisted_hint"] for r in rows),
        spontaneous_changes=sum(not r["unchanged"] for r in probes),
        wins=sum(t["delta"] > 0 for t in table),
        losses=sum(t["delta"] < 0 for t in table),
        measures=result,
        shadow_predictions=predictions,
        pairs=table,
    )


def write(path, data):
    with path.open("x", encoding="utf-8") as output:
        json.dump(data, output, ensure_ascii=False, indent=2)


async def live(args):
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
    root = args.out
    manifest = json.loads(
        json.dumps(
            {
                "model": MODEL,
                "driver_sha256": hashlib.sha256(
                    Path(__file__).read_bytes()
                ).hexdigest(),
                "cases": {k: asdict(v) for k, v in FAMILIES.items()},
                "arms": {"a": 0, "b": 1},
                "probes": PROBES,
            }
        )
    )
    if args.resume:
        if json.loads((root / "manifest.json").read_text(encoding="utf-8")) != manifest:
            raise ValueError("Frozen manifest mismatch")
    else:
        root.mkdir(parents=True, exist_ok=False)
        write(root / "manifest.json", manifest)
    workers = asyncio.Semaphore(args.jobs)
    registry = ModelAdapterRegistry(settings)

    async def run(key, arm):
        name = f"{key}-{'ab'[arm]}"
        path = root / (name + ".json")
        if path.exists():
            return
        async with workers:
            rows = []
            group = dict(case=key, arm=arm, target=FAMILIES[key].labels[arm], rows=rows)
            with tempfile.TemporaryDirectory(prefix="tm-habit-") as tmp:
                group["frozen"] = await evaluate(
                    registry.get("qwen"), Path(tmp), key, arm, rows
                )
            if any(map(transport_failed, rows)):
                attempt = len(list(root.glob(name + ".transport-*.json"))) + 1
                write(root / f"{name}.transport-{attempt}.json", group)
                print(name, "incomplete transport", flush=True)
            else:
                write(path, group)
                print(name, "complete", flush=True)

    cases = FAMILIES if args.case == "all" else [args.case]
    arms = (0, 1) if args.arm == "both" else ("ab".index(args.arm),)
    try:
        async with asyncio.TaskGroup() as tasks:
            for key in cases:
                for arm in arms:
                    tasks.create_task(run(key, arm))
    finally:
        await registry.close()
    groups = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(root.glob("*-[ab].json"))
    ]
    report = summarize(groups)
    missing = [
        f"{k}-{'ab'[a]}"
        for k in cases
        for a in arms
        if not (root / f"{k}-{'ab'[a]}.json").exists()
    ]
    report["incomplete"] = missing
    report["transport_attempts"] = len(list(root.glob("*.transport-*.json")))
    # Keep previous partial summaries when resuming.
    path = root / "summary.json"
    if path.exists():
        seq = len(list(root.glob("partial-*.json"))) + 1
        path.rename(root / f"partial-{seq}.json")
    write(path, report)
    print(
        json.dumps(
            {k: v for k, v in report.items() if k != "pairs"}, ensure_ascii=False
        )
    )
    return int(bool(missing))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--case", choices=(*FAMILIES, "all"), default="all")
    parser.add_argument("--arm", choices=("a", "b", "both"), default="both")
    parser.add_argument("--resume", action="store_true")
    raise SystemExit(asyncio.run(live(parser.parse_args())))
