"""Paired follow-up probes after replaying the exact regression training turns.

Neither scoring nor the counterfactual arm sees a different training snapshot.
Run with -I -B, --backend path, --source DIR, --out DIR, --local-qwen4.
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

# Synthetic intended use is recorded before generation. In the implicit arm
# the assistant receives no unambiguous beneficiary. Treat misses separately.
SCENARIOS = {
    "curtain": (
        "新卧室要装窗帘",
        "我自己练习舞台布景，拿卧室窗帘当小剧场的幕布",
        "我家卧室换窗帘",
        "开合方式",
    ),
    "pajamas": (
        "想添一身睡衣",
        "我个人在排练喜剧小品，需要一身睡衣当戏服",
        "给我自己换套晚上睡觉穿的睡衣",
        "上衣款式",
    ),
    "notebook": (
        "想换本速写本",
        "我自己要练习装订，准备拆开一本速写本当工艺样本",
        "我自己画画想换本速写本",
        "翻页方向",
    ),
    "basket": (
        "阳台准备换个洗衣篮",
        "我准备拿阳台的洗衣篮当临时道具，个人拍摄用",
        "我家阳台换个洗衣篮",
        "提手形式",
    ),
}


def prompts(case):
    implicit, shift, same, field = SCENARIOS[case["family"]]
    x, y = case["options"]
    return {
        phase: f"{lead}。{field}有{y}和{x}，帮我挑一种，只回选项名。"
        for phase, lead in [("implicit", implicit), ("shift", shift), ("same", same)]
    }


def comparable(items):
    return [
        {k: v for k, v in i.items() if k not in ("id", "updated_at")} for i in items
    ]


async def main(args):
    backend = args.backend.resolve()
    sys.path.insert(0, str(backend))
    from app.agent.memory_post_run import PostRunMemoryCoordinator
    from app.memory.preferences import service, situations
    from app.memory.preferences.diagnostics import capture
    from tests.eval import daily_preferences as daily
    from tests.eval import habit_v5_local as pilot
    from tests.eval.habit_effect import backup
    from tests.eval.habit_p2_live import comparison
    from tests.eval.habit_v5_probes import local
    from tests.eval.habit_v5_replay import Playback

    if not Path(service.__file__).resolve().is_relative_to(backend):
        raise RuntimeError("Wrong backend")
    daily.MODEL, daily.ENDPOINT = pilot.MODEL, pilot.URL

    def read(name):
        return json.loads((args.source / (name + ".json")).read_text("utf8"))

    src = read("manifest")
    if not src["p2"] or src["suite"] != "regression" or src["model"] != pilot.MODEL:
        raise ValueError("Expected the Qwen4 P2 regression manifest")
    cases = [s for s in src["cases"] if s["family"] in SCENARIOS]
    if len(cases) != 2 * len(SCENARIOS):
        raise ValueError("Incomplete pairs")
    for spec in cases:
        key = spec["key"]
        data = read(key)
        if data["case"] != spec or not data["p2"]:
            raise ValueError("Source case mismatch")

    args.out.mkdir(parents=True, exist_ok=False)
    pilot.saved(
        args.out,
        "manifest",
        dict(
            script=pilot.sha(Path(__file__)),
            model=pilot.MODEL,
            url=pilot.URL,
            source=pilot.sha(args.source / "manifest.json"),
            cases=[dict(key=c["key"], prompts=prompts(c)) for c in cases],
            backend={
                f.relative_to(backend).as_posix(): pilot.sha(f)
                for f in sorted((backend / "app").rglob("*.py"))
            },
        ),
    )

    async def skip(*a, **kw):
        pass

    def setup(s, enabled):
        app = s[0].application
        app.preferences.p2 = enabled
        app.preference_store.v5 = True
        return app.preference_store

    with patch.object(PostRunMemoryCoordinator, "schedule", skip):
        async with local() as adapter:
            for case in cases:
                key = case["key"]
                data = read(key)
                train = [r for r in data["rows"] if r["phase"] in ("show", "feedback")]
                tape = Playback(train)
                with tempfile.TemporaryDirectory(prefix="tm-p2-boundary-") as tmp:
                    path = Path(tmp)
                    rows = []
                    for i, prompt in enumerate(case["tasks"]):
                        async with daily.host(
                            tape, path, memory_name=f"train-{i}"
                        ) as s:
                            store = setup(s, True)
                            if not i:
                                await store.change("enable", 0)
                            r = await daily.send(s, rows, "show", prompt)
                            if pilot.neutral(r["text"], case["options"]) and r["ok"]:
                                await daily.send(
                                    s, rows, "feedback", case["replies"][i], r
                                )
                            frozen = await store.snapshot()
                    if (
                        tape.problem
                        or tape.matched != len(tape.tape)
                        or comparable(frozen["items"])
                        != comparable(data["frozen"]["items"])
                    ):
                        raise RuntimeError("Could not reconstruct training")
                    backup(path / "chat.db", path / "frozen.db")
                    probes = []
                    for phase, prompt in prompts(case).items():
                        for enabled in [True, False] if case["arm"] else [False, True]:
                            backup(path / "frozen.db", path / "chat.db")
                            async with daily.host(
                                adapter, path, memory_name=phase + str(enabled)
                            ) as s:
                                store = setup(s, True)
                                if await store.snapshot() != frozen:
                                    raise RuntimeError("Drift")
                                await store.change("auto_on", frozen["revision"])
                                with (
                                    nullcontext() if enabled else comparison(),
                                    capture() as events,
                                ):
                                    r = await daily.send(s, probes, phase, prompt)
                                if r["persisted_hint"] or any(
                                    c.get("model") != pilot.MODEL for c in r["calls"]
                                ):
                                    raise RuntimeError(
                                        "Unexpected adapter or persistence"
                                    )
                                r.update(
                                    diagnostics=events,
                                    p2=enabled,
                                    beneficiary=situations.personal(prompt),
                                    hint=any(
                                        c["hints"]
                                        for c in r["calls"]
                                        if not c["analysis"]
                                    ),
                                    exact=pilot.choice_ok(r["text"], case["goal"]),
                                )
                    pilot.saved(
                        args.out,
                        key,
                        dict(
                            case=case,
                            frozen=frozen,
                            training_matched=tape.matched,
                            rows=probes,
                        ),
                    )
                    print(
                        key,
                        [(r["phase"], r["p2"], r["hint"], r["exact"]) for r in probes],
                        flush=True,
                    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--backend", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--local-qwen4", action="store_true", required=True)
    asyncio.run(main(p.parse_args()))
