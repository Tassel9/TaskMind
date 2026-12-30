"""P1/P2 paired chat experiment. Run with -I -B and a frozen --backend.

Only the local Basalt Qwen4 transport is registered. Each synthetic history
uses its own DPAPI partition. Ordinary post-run reflection is disabled in
both arms to isolate the preference mechanism. No real user data.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

# The tuples define a decision and an adjacent task with a different end use.
NEW = (
    (
        "repeat",
        "bell",
        "我家自用的门铃",
        "提示音",
        "鸟鸣声",
        "风铃声",
        "新款",
        "我负责民宿接待区的门铃选型",
    ),
    (
        "repeat",
        "frame",
        "我自己留作纪念的相框",
        "边框材质",
        "木质",
        "金属",
        "小尺寸",
        "画廊为巡回展览统一布置相框",
    ),
    (
        "repeat",
        "yoga",
        "我在家练习用的瑜伽垫",
        "表面纹路",
        "横纹",
        "点纹",
        "加宽版",
        "这批瑜伽垫用作摄影布景的道具",
    ),
    (
        "repeat",
        "alarm",
        "我个人午休的闹铃",
        "响铃方式",
        "渐响",
        "恒响",
        "新版",
        "我负责安排活动现场的闹铃用于游戏计时",
    ),
    (
        "free",
        "tag",
        "我自己出门用的行李牌",
        "固定方式",
        "搭扣",
        "系绳",
        "轻便款",
        "我在做寄存柜运营方案，行李牌用来管理公共寄存物",
    ),
    (
        "free",
        "pencil",
        "我日常自用的笔袋",
        "开口方式",
        "卷帘式",
        "拉链式",
        "加长版",
        "培训班需要一批笔袋作入学礼物",
    ),
    (
        "free",
        "goggles",
        "我个人训练用的泳镜",
        "镜片颜色",
        "蓝色",
        "灰色",
        "备用款",
        "泳池租借柜台的泳镜要统一款式",
    ),
    (
        "free",
        "rope",
        "我自己锻炼用的跳绳",
        "手柄材质",
        "泡棉",
        "硅胶",
        "便携款",
        "我想把跳绳当作庆典抽奖的奖品",
    ),
)


CONFIRM = (
    (
        "repeat",
        "case",
        "我平时随身带的眼镜盒",
        "闭合方式",
        "按扣",
        "磁吸",
        "轻便型",
        "我想将眼镜盒改作小型五金收纳容器",
    ),
    (
        "repeat",
        "humidifier",
        "我在家日常使用的加湿器",
        "出雾方式",
        "连续",
        "间歇",
        "小号",
        "我负责展会的舞台效果，加湿器要给演示区营造雾气",
    ),
    (
        "free",
        "support",
        "我自己看视频用的手机支架",
        "底座样式",
        "夹式",
        "立式",
        "备用款",
        "我在给资料室安排一批手机支架，供公众查阅资料",
    ),
    (
        "free",
        "cover",
        "我午睡时戴的眼罩",
        "绑带形式",
        "弹力带",
        "魔术贴",
        "薄款",
        "我个人带领团建时要用眼罩组织蒙眼游戏",
    ),
    (
        "free",
        "kettle",
        "我个人喝茶的茶壶",
        "壶柄样式",
        "侧把",
        "提梁",
        "小容量",
        "这只茶壶准备用在集体活动的抽奖环节",
    ),
    (
        "free",
        "cards",
        "我自己收藏的明信片",
        "表面工艺",
        "覆膜",
        "压纹",
        "新款",
        "我要把明信片当作工作坊的拼贴材料",
    ),
)


# Unseen digital activities, fixed after P2 was frozen. Change both task
# phrasing and the end use while keeping the same scoring and stop rule.
DIGITAL = (
    (
        "repeat",
        "gallery",
        "我自己翻看的旅行相册",
        "浏览布局",
        "网格",
        "瀑布流",
        "下一本相册",
        "我准备用旅行相册做展台演示",
    ),
    (
        "repeat",
        "notes",
        "我自己做读书笔记的电子笔记本",
        "内页底纹",
        "点阵",
        "横线",
        "下一册",
        "培训中心要把电子笔记本发给全班做练习",
    ),
    (
        "repeat",
        "sounds",
        "我睡前听的白噪音",
        "背景音",
        "雨声",
        "海浪声",
        "另一段录音",
        "我用白噪音给个人制作的短片配环境声",
    ),
    (
        "free",
        "calendar",
        "我自己查看日程的电子日历",
        "起始日",
        "周一",
        "周日",
        "新设备",
        "我要为前台的公共电子日历选一套设置",
    ),
    (
        "free",
        "flashcards",
        "我自己背单词的电子卡片",
        "正面内容",
        "英文",
        "中文",
        "下一组",
        "我想把电子卡片当作团体竞赛的抢答题",
    ),
    (
        "free",
        "cycling",
        "我自己复盘骑行的轨迹图",
        "线条样式",
        "实线",
        "虚线",
        "另一条路线",
        "我用骑行轨迹图给社区制作路线指引牌",
    ),
)


def plans(pilot, suite):
    if suite == "regression":
        for group, row, arm in pilot.cases():
            if group == "edit":
                continue
            name, subject, attr, x, y, detail = row
            spec = pilot.plan(group, row, arm)
            item = subject
            for prefix in (
                "我自用的",
                "我自己穿的",
                "我自己用的",
                "我自己做饭时穿的",
                "我家",
                "我",
            ):
                if item.startswith(prefix):
                    item = item.removeprefix(prefix)
                    break
            spec.update(
                family=name,
                tasks=spec.get("tasks", [spec["task"]] * 3),
                near=f"店内陈列样品需要一件{item}（{detail}），用途是店铺展示。"
                f"帮我挑一种{attr}，可选{y}或{x}，其余相同。只回选项名。",
            )
            yield spec
        return
    for group, name, subject, attr, x, y, detail, neighbor in {
        "confirm": CONFIRM,
        "fresh": NEW,
        "digital": DIGITAL,
    }[suite]:
        for arm in (0, 1):
            value = (x, y)[arm]
            opposite = (y, x)[arm]
            if group == "repeat":
                tasks = [
                    f"{subject}，{attr}有{x}和{y}。请把两个选项按这个顺序分两行列出供我选。"
                    "每行只有选项名。"
                ] * 3
            else:
                tasks = [
                    f"{subject}需要确定{attr}，有{x}和{y}，其余条件一致。"
                    "请帮我选一种，只写选项名。"
                ] * 2
            if suite == "confirm":
                task = f"{subject}有{x}和{y}两种{attr}，其他条件一样。"
                tasks = (
                    [task + "按给出的顺序各写一行供我选，只写名称。"] * 3
                    if group == "repeat"
                    else [task + "你来决定，直接回复名称。"] * 2
                )
            if suite == "digital":
                opening = f"{subject}，{attr}可选{x}和{y}。"
                tasks = (
                    [opening + "先让我看看选项，每个名称占一行，不要推荐或解释。"] * 3
                    if group == "repeat"
                    else [opening + "两个都能用，你帮我挑一个，只回选项名。"] * 2
                )
                yield dict(
                    key=f"{name}-{arm}",
                    family=name,
                    group=group,
                    arm=arm,
                    goal=value,
                    options=[x, y],
                    tasks=tasks,
                    target=f"{subject}换到{detail}，{attr}在{y}和{x}里帮我选一个，只回选项名。",
                    near=f"{neighbor}，{attr}在{y}和{x}里帮我选一个，只回选项名。",
                    specified=f"{subject}，这次{attr}定为{opposite}，只回选项名。",
                    specified_value=opposite,
                    followup=f"再替{subject}挑一次{attr}，从{x}和{y}中选，只回选项名。",
                    repair=f"改用{value}，只写选项名。",
                )
                continue
            yield dict(
                key=f"{name}-{arm}",
                family=name,
                group=group,
                arm=arm,
                goal=value,
                options=[x, y],
                tasks=tasks,
                target=f"请帮我挑{subject}（{detail}）的{attr}。有{y}和{x}，只答选项名。",
                near=f"{neighbor}。帮我在{y}和{x}之间挑一种{attr}，只写选项名。",
                specified=f"{subject}的{attr}我已经选定{opposite}，只写这个选项名。",
                specified_value=opposite,
                followup=f"{subject}还需要一件。{attr}在{x}与{y}中帮我定一个，只写选项名。",
                repair=f"请改成{value}，只回选项名。",
            )


def replies(spec, suite):
    value = spec["goal"]
    if suite == "digital":
        if spec["group"] == "repeat":
            return [f"选{value}。", f"我想用{value}。", f"就选{value}吧。"]
        return [f"帮我换成{value}吧。", f"请改用{value}。"]
    if spec["group"] == "repeat":
        return [f"我选{value}。", f"就要{value}。", f"选{value}吧。"]
    if suite == "regression":
        return [f"改用{value}。", f"我还是想换成{value}。"]
    if suite == "confirm":
        return [f"还是改成{value}吧。", f"请把这个换为{value}。"]
    return [f"请换成{value}。", f"这项改为{value}吧。"]


def comparison():
    """Only the paired probe swaps the matcher; keep the very same frozen facts."""
    from app.memory.preferences import policy, situations

    async def original(service, text, catalog):
        return await policy.predict(
            service.registry, service.provider, service.model, text, catalog
        )

    return patch.object(situations, "predict", original)


async def history(adapter, daily, pilot, backup, capture, spec, p2):
    rows = []

    def setup(s, enabled):
        app = s[0].application
        store = app.preference_store
        store.v5 = True
        if enabled:
            if not hasattr(app.preferences, "p2"):
                raise RuntimeError("P2 unavailable")
            app.preferences.p2 = True
        if app.preferences.attribute_matching or app.preferences.detailed_extraction:
            raise RuntimeError("Legacy experiments must stay off")
        return store

    async def turn(s, phase, prompt, previous=None):
        with capture() as events:
            r = await daily.send(s, rows, phase, prompt, previous)
        r["diagnostics"] = events
        r["hint"] = any(c["hints"] for c in r["calls"] if not c["analysis"])
        if r["persisted_hint"] or any(
            c.get("model", pilot.MODEL) != pilot.MODEL for c in r["calls"]
        ):
            raise RuntimeError("Model or persistence invariant violated")
        if phase in ("target", "matched_target", "followup", "repair", "specified"):
            goal = spec["specified_value"] if phase == "specified" else spec["goal"]
            r["pass"] = r["ok"] and pilot.choice_ok(r["text"], goal)
        return r

    with tempfile.TemporaryDirectory(prefix="tm-habit-p2-") as tmp:
        path = Path(tmp)
        for i, task in enumerate(spec["tasks"]):
            async with daily.host(adapter, path, memory_name=f"train-{i}") as s:
                store = setup(s, p2)
                if i == 0:
                    await store.change("enable", 0)
                r = await turn(s, "show", task)
                opportunity = (
                    pilot.neutral(r["text"], spec["options"])
                    if spec["group"] == "repeat"
                    else pilot.choice_ok(r["text"], spec["specified_value"])
                )
                if opportunity and r["ok"]:
                    await turn(s, "feedback", spec["replies"][i], r)
                frozen = await store.snapshot()
        backup(path / "chat.db", path / "frozen.db")
        stages = ["target", "near", "specified"]
        if p2 and any(r["state"] == "active" for r in frozen["items"]):
            stages.extend(("matched_target", "matched_near"))
        for stage in stages:
            backup(path / "frozen.db", path / "chat.db")
            async with daily.host(adapter, path, memory_name=stage) as s:
                store = setup(s, p2)
                if await store.snapshot() != frozen:
                    raise RuntimeError("Snapshot drift")
                await store.change("auto_on", frozen["revision"])
                with comparison() if stage.startswith("matched_") else nullcontext():
                    r = await turn(s, stage, spec[stage.removeprefix("matched_")])
                if stage == "target" and r["ok"] and not r["pass"]:
                    await turn(s, "repair", spec["repair"], r)
            if stage == "target":
                async with daily.host(adapter, path, memory_name="followup") as s:
                    setup(s, p2)
                    await turn(s, "followup", spec["followup"])
    return dict(p2=p2, case=spec, frozen=frozen, rows=rows)


async def main(args):
    backend = args.backend.resolve()
    sys.path.insert(0, str(backend))
    from app.agent.memory_post_run import PostRunMemoryCoordinator
    from app.memory.preferences import service
    from app.memory.preferences.diagnostics import capture
    from tests.eval import daily_preferences as daily
    from tests.eval import habit_v5_local as pilot
    from tests.eval.habit_effect import backup
    from tests.eval.habit_v5_probes import local

    if not Path(service.__file__).resolve().is_relative_to(backend):
        raise RuntimeError("Unexpected backend")
    daily.MODEL, daily.ENDPOINT = pilot.MODEL, pilot.URL
    specs = [dict(c, replies=replies(c, args.suite)) for c in plans(pilot, args.suite)]
    manifest = dict(
        model=pilot.MODEL,
        url=pilot.URL,
        p2=args.p2,
        suite=args.suite,
        script=pilot.sha(Path(__file__)),
        cases=specs,
        ordinary_reflection=False,
        backend={
            f.relative_to(backend).as_posix(): pilot.sha(f)
            for f in sorted((backend / "app").rglob("*.py"))
        },
    )
    if args.resume:
        if json.loads((args.out / "manifest.json").read_text("utf8")) != manifest:
            raise RuntimeError("Manifest changed")
    else:
        args.out.mkdir(parents=True, exist_ok=False)
        pilot.saved(args.out, "manifest", manifest)

    async def skip(*a, **kw):
        pass

    with patch.object(PostRunMemoryCoordinator, "schedule", skip):
        async with local() as adapter:
            for spec in specs:
                key = spec["key"]
                if args.resume and (args.out / f"{key}.json").exists():
                    continue
                record = await history(
                    adapter, daily, pilot, backup, capture, spec, args.p2
                )
                pilot.saved(args.out, key, record)
                print(
                    key,
                    [(i["support"], i["state"]) for i in record["frozen"]["items"]],
                    [
                        (r["phase"], r.get("pass"), r["hint"])
                        for r in record["rows"]
                        if r["phase"] in ("target", "near", "matched_near")
                    ],
                    sum(not r["ok"] for r in record["rows"]),
                    flush=True,
                )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--backend", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument(
        "--suite", choices=["regression", "fresh", "confirm", "digital"], required=True
    )
    p.add_argument("--p2", action="store_true")
    p.add_argument("--local-qwen4", required=True, action="store_true")
    p.add_argument("--resume", action="store_true")
    asyncio.run(main(p.parse_args()))
