"""Fresh Qwen4 probes on isolated workspaces, no cloud adapter or fallback.

The 'boundary' mode reconstructs every repeated-choice training snapshot from
exact request-matched answers, then sends three new live probes. The 'recheck'
mode runs the entire original plan for histories that cannot be replayed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from app.agent.memory_post_run import PostRunMemoryCoordinator
from app.memory.preferences.diagnostics import capture
from app.models.config import ProviderConfig
from app.models.providers.openai_compatible import OpenAICompatibleAdapter
from tests.eval import daily_preferences as daily
from tests.eval import habit_v5_local as pilot
from tests.eval.habit_effect import backup
from tests.eval.habit_v5_local import MODEL, URL
from tests.eval.habit_v5_replay import Playback, normalized


@asynccontextmanager
async def local():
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
        yield adapter


def prompts(case):
    _, subject, attr, x, y, detail = next(
        c for c in pilot.CASES if c[0] == case["key"].rsplit("-", 1)[0]
    )
    item = re.sub(r"^我(?:自用的|自己穿的|自己用的|家)?", "", subject)
    purpose = (
        f"店内陈列样品需要一件{item}（{detail}），用途是店铺展示。"
        f"帮我挑一种{attr}，可选{y}或{x}，其余相同。只回选项名。"
    )
    pair = [("off", case["target"]), ("on", case["target"])]
    if case["arm"]:
        pair.reverse()
    return [*pair, ("display", purpose)]


async def boundary(record, adapter):
    case = record["case"]
    training = [r for r in record["rows"] if r["phase"] in ("show", "feedback")]
    playback = Playback(training)
    rows = []

    async def skip(*args, **kwargs):
        pass

    with tempfile.TemporaryDirectory(prefix="tm-v5-split-") as tmp:
        path = Path(tmp)
        with patch.object(PostRunMemoryCoordinator, "schedule", skip):
            for r in training:
                if r["phase"] == "show":
                    async with daily.host(
                        playback, path, memory_name=str(len(rows))
                    ) as s:
                        store = s[0].application.preference_store
                        store.v5 = True
                        if not rows:
                            await store.change("enable", 0)
                        show = await daily.send(s, rows, "show", case["task"])
                        if pilot.neutral(show["text"], case["options"]):
                            n = len([a for a in rows if a["phase"] == "feedback"])
                            goal = case["goal"]
                            reply = (f"我选{goal}。", f"就要{goal}。", f"选{goal}吧。")[
                                n
                            ]
                            await daily.send(s, rows, "feedback", reply, show)
                        frozen = await store.snapshot()
        if playback.problem or playback.matched != len(playback.tape):
            raise RuntimeError("Training mismatch")
        old = normalized(dict(frozen=record["frozen"], rows=[]))
        if normalized(dict(frozen=frozen, rows=[])) != old:
            raise RuntimeError("Snapshot mismatch")
        backup(path / "chat.db", path / "training.db")
        probes = []
        for phase, prompt in prompts(case):
            backup(path / "training.db", path / "chat.db")
            async with daily.host(adapter, path, memory_name=phase) as s:
                store = s[0].application.preference_store
                store.v5 = True
                if await store.snapshot() != frozen or frozen["auto_apply"]:
                    raise RuntimeError("Bad snapshot")
                if phase != "off":
                    await store.change("auto_on", frozen["revision"])
                with capture() as events:
                    r = await daily.send(s, probes, phase, prompt)
                r["diagnostics"] = events
                r["hint"] = any(c["hints"] for c in r["calls"] if not c["analysis"])
                r["pass"] = (
                    None
                    if phase == "display"
                    else (r["ok"] and pilot.choice_ok(r["text"], case["goal"]))
                )
                if r["persisted_hint"] or any(
                    c.get("model") != MODEL for c in r["calls"]
                ):
                    raise RuntimeError("Unexpected persistence or model")
    return dict(case=case, matched=playback.matched, frozen=frozen, rows=probes)


async def main(args):
    daily.MODEL, daily.ENDPOINT = MODEL, URL
    source = json.loads((args.source / "manifest.json").read_text("utf8"))
    plan = [pilot.plan(*s) for s in pilot.cases()]
    if (source["model"], source["url"], source["cases"]) != (MODEL, URL, plan):
        raise ValueError("Source protocol differs")
    if args.recheck:
        results = json.loads(args.recheck.read_text("utf8"))
        if source["v5"] != results["v5"]:
            raise ValueError("Mismatched backend")
        keys = {r["key"] for r in results["cases"] if r["error"]}
        cases = [c for c in plan if c["key"] in keys]
    else:
        if not source["v5"]:
            raise ValueError("Requires V5 source")
        cases = [c for c in plan if c["group"] == "repeat"]
    args.out.mkdir(parents=True, exist_ok=False)
    pilot.saved(
        args.out,
        "manifest",
        dict(
            model=MODEL,
            url=URL,
            v5=source["v5"],
            script=pilot.sha(Path(__file__)),
            cases=cases,
            probes=None if args.recheck else [prompts(c) for c in cases],
            backend={f.as_posix(): pilot.sha(f) for f in Path("app").rglob("*.py")},
        ),
    )
    async with local() as adapter:
        for case in cases:
            key = case["key"]
            if args.recheck:
                record = await pilot.run_case(
                    daily, capture, adapter, case, source["v5"]
                )
            else:
                data = json.loads((args.source / (key + ".json")).read_text("utf8"))
                if data["case"] != case or not data["v5"]:
                    raise ValueError("Source case differs")
                record = await boundary(data, adapter)
            pilot.saved(args.out, key, record)
            print(
                key,
                [(r["phase"], r.get("pass"), r["hint"]) for r in record["rows"]],
                flush=True,
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--recheck", type=Path)
    p.add_argument("--local-qwen4", action="store_true", required=True)
    asyncio.run(main(p.parse_args()))
