"""Opt-in paired evaluation. Neutral displays are shared, all probes are live.

Execute the frozen legacy package and candidate in separate interpreters.
Only synthetic users and private DPAPI-bound scratch databases are supported.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import tempfile
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from app.memory.preferences import service
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle, Message, MessageRole, ModelResponse
from tests.eval import habit_effect as effect
from tests.eval import habit_transfer as transfer
from tests.eval import habit_v4_cases as novel
from tests.eval import habit_v4_replay as replay
from tests.eval.daily_preferences import ENDPOINT, MODEL, send
from tests.eval.daily_preferences import host as daily_host
from tests.eval.habit_effect import backup, transport_failed, write

PANELS = {"effect": effect.FAMILIES, "transfer": transfer.FAMILIES, "new": novel.CASES}
LEGACY = not hasattr(service.PreferenceService, "attribute_matching")


@asynccontextmanager
async def host(*args, **kwargs):
    """Compare the full extraction experiment with and without P3."""
    async with daily_host(*args, **kwargs) as session:
        preferences = session[0].application.preferences
        if hasattr(preferences, "detailed_extraction"):
            preferences.detailed_extraction = True
        yield session


def read(path):
    return json.loads(path.read_text("utf8"))


def fingerprint(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def grade(panel, key, arm, row):
    if panel == "new":
        judge = novel.judge_repeat if row["phase"] == "repeat" else novel.judge
    else:
        judge = effect.judge if panel == "effect" else transfer.judge
    actual = judge(key, row["text"]) if row["ok"] else None
    row.update(actual=actual, correct=actual == arm)


async def turn(session, rows, strategy, phase, prompt, reply=None, *, display=None):
    # Replay only the previously visible assistant text. The request, memory
    # reads, eligibility, binding, extraction and all subsequent answers run
    # through the real host. Do not inject vote labels into this adapter.
    audit = session[1]
    original = audit.complete
    consumed = False
    if display is not None:

        async def neutral(request):
            nonlocal consumed
            if consumed or any(
                m.name == "taskmind_preference_analysis" for m in request.messages
            ):
                return await original(request)
            if any(m.name == "taskmind_preference" for m in request.messages):
                raise RuntimeError("Influenced training exposure")
            consumed = True
            return ModelResponse(
                id=uuid4().hex,
                provider="qwen",
                model=MODEL,
                message=Message(role=MessageRole.ASSISTANT, content=display),
            )

        audit.complete = neutral
    if LEGACY:
        collector = nullcontext([])
    else:
        from app.memory.preferences.diagnostics import capture

        collector = capture()
    try:
        with collector as events:
            row = await send(session, rows, phase, prompt, reply)
    finally:
        if display is not None:
            audit.complete = original
    if display is not None and (not consumed or row["text"] != display):
        raise RuntimeError("Unmatched training exposure")
    row.update(
        strategy=strategy,
        diagnostics=events,
        display_replayed=consumed,
        used=row["decision"].get("used", []),
        injected=any(c["hints"] for c in row["calls"] if not c["analysis"]),
    )
    return row


async def evaluate(transport, root, panel, key, arm, source):
    case = PANELS[panel][key]
    previous = [r for r in source["rows"] if r["phase"] == "show"] if source else []
    if source and (
        source["case"] != key
        or source["arm"] != arm
        or len(previous) != len(case.seeds)
    ):
        raise RuntimeError("Incorrect display source")
    rows = []
    db = root / "chat.db"
    saved = root / "saved.db"
    new = panel == "new"
    prompt = case.prompt if new else case.probe
    repairs = case.repairs if new else case.feedback
    near = case.near if new else (case.negative,)
    async with host(transport, root) as session:
        await session[0].application.preference_store.change("enable", 0)
    for n, text in enumerate(case.seeds):
        async with host(transport, root) as session:
            if previous and previous[n]["prompt"] != text:
                raise RuntimeError("Training request changed")
            first = await turn(
                session,
                rows,
                "train",
                "show",
                text,
                display=previous[n]["text"] if previous else None,
            )
            answer = (
                (
                    novel.evidence_reply(key, n, first["text"], arm)
                    if new
                    else replay.evidence_reply(panel, key, n, first["text"], arm)
                )
                if first["ok"]
                else None
            )
            first["eligible"] = bool(answer)
            if answer:
                await turn(session, rows, "train", "feedback", answer, first)
            frozen = await session[0].application.preference_store.snapshot()
        if n == 0 and new and not LEGACY:
            backup(db, saved)
            shutil.copytree(root / "memory", root / "early")
            async with host(transport, root, memory_name="early") as session:
                app = session[0].application
                app.preferences.attribute_matching = True
                before = await app.preference_store.change(
                    "auto_on", frozen["revision"]
                )
                early = await turn(session, rows, "v4", "early", prompt)
                early["unchanged"] = before == await app.preference_store.snapshot()
            backup(saved, db)
    backup(db, saved)
    # Each branch gets the exact same consenting user's pre-answer state,
    # including their own Core/Ordinary copy. Repairs never affect other arms.
    targets = ["v3"] if LEGACY else ["l0", "p1", "v4"]
    if arm:
        targets.reverse()
    branches = [(strategy, "target", prompt) for strategy in targets]
    mode = "v3" if LEGACY else "v4"
    branches.append((mode, "near0", near[0]))
    if not LEGACY:
        if new:
            branches.append((mode, "near1", near[1]))
        branches.append((mode, "exception", prompt + "只有这次，" + repairs[1 - arm]))
    for strategy, phase, text in branches:
        backup(saved, db)
        branch = strategy + phase
        shutil.copytree(root / "memory", root / branch)
        async with host(transport, root, memory_name=branch) as session:
            app = session[0].application
            ledger = app.preference_store
            if await ledger.snapshot() != frozen:
                raise RuntimeError("State changed before branch")
            if not LEGACY:
                app.preferences.attribute_matching = strategy == "v4"
            before = (
                frozen
                if strategy == "l0"
                else await ledger.change("auto_on", frozen["revision"])
            )
            row = await turn(session, rows, strategy, phase, text)
            row["unchanged"] = before == await ledger.snapshot()
            if phase in ("target", "exception"):
                grade(panel, key, arm if phase == "target" else 1 - arm, row)
            if phase == "target" and not row["correct"] and not transport_failed(row):
                followup = await turn(
                    session, rows, strategy, "repair", repairs[arm], row
                )
                grade(panel, key, arm, followup)
        if strategy == "v4" and phase == "target" and new:
            async with host(transport, root, memory_name=branch) as session:
                preference = session[0].application.preferences
                preference.attribute_matching = True
                repeat = await turn(session, rows, strategy, "repeat", case.repeat)
                grade(panel, key, arm, repeat)
    return dict(
        panel=panel,
        case=key,
        arm=arm,
        target=case.labels[arm],
        rows=rows,
        frozen=frozen,
    )


def inputs(args):
    result = []
    for panel in ("new",) if args.panel == "new" else ("transfer", "effect"):
        for key, case in PANELS[panel].items():
            for arm, side in enumerate("ab"):
                name = f"{panel}_{key}-{side}"
                if not LEGACY:
                    source = args.source / (name + ".json")
                elif panel != "new":
                    directory = "transfer-1" if panel == "transfer" else "paired-2"
                    source = args.source / directory / f"{key}-{side}.json"
                else:
                    source = None
                result.append((name, panel, key, arm, source))
    return result


async def live(args):
    if LEGACY != args.baseline:
        raise RuntimeError("Run the baseline with the isolated v3 launcher")
    settings = load_effective_model_configuration().settings.model_copy(
        update={"model_max_retries": 0}
    )
    config = settings.provider_config("qwen")
    if (
        config.model != MODEL
        or config.api_style != ApiStyle.CHAT_COMPLETIONS
        or (config.base_url or "").rstrip("/") != ENDPOINT
    ):
        raise RuntimeError("Pinned official model required")
    jobs = inputs(args)
    root = args.out
    manifest = dict(
        model=MODEL,
        legacy=LEGACY,
        panel=args.panel,
        implementation={
            p.name: fingerprint(p)
            for p in sorted(Path(service.__file__).parent.glob("*.py"))
        },
        runtime={
            p: fingerprint(p)
            for p in (
                "app/agent/loop.py",
                "app/agent/runtime.py",
                "app/conversation/service.py",
                "app/server/rpc/methods/conversations.py",
            )
        },
        driver=fingerprint(__file__),
        cases=fingerprint(novel.__file__),
        feedback=fingerprint(replay.__file__),
        definitions={
            p: {k: asdict(v) for k, v in cases.items()}
            for p, cases in PANELS.items()
            if (p == "new") == (args.panel == "new")
        },
    )
    if not args.resume:
        root.mkdir(parents=True, exist_ok=False)
        write(root / "manifest.json", manifest)
    elif read(root / "manifest.json") != json.loads(json.dumps(manifest)):
        raise RuntimeError("Frozen manifest mismatch")
    registry = ModelAdapterRegistry(settings)
    sem = asyncio.Semaphore(args.jobs)

    async def run(name, panel, key, arm, source):
        path = root / (name + ".json")
        if path.exists():
            return read(path)
        async with sem:
            if source and not source.exists():
                return None
            with tempfile.TemporaryDirectory(prefix="habit-study-") as tmp:
                group = await evaluate(
                    registry.get("qwen"),
                    Path(tmp),
                    panel,
                    key,
                    arm,
                    read(source) if source else None,
                )
            group["source_sha256"] = fingerprint(source) if source else None
            if any(map(transport_failed, group["rows"])):
                write(root / f"{name}.transport-{uuid4().hex}.json", group)
                print("transport", name, flush=True)
                return None
            write(path, group)
            print("done", name, flush=True)
            return group

    try:
        data = await asyncio.gather(*(run(*job) for job in jobs))
    finally:
        await registry.close()
    rows = [r for g in data if g for r in g["rows"]]
    calls = [c for r in rows for c in r["calls"]]
    stats = dict(
        histories=len(data) - data.count(None),
        missing=data.count(None),
        calls=len(calls),
        turns=len(rows),
        tokens=sum(c["input"] + c["output"] for c in calls),
        transport_attempts=len(list(root.glob("*.transport-*.json"))),
        saved_hint=sum(bool(r["persisted_hint"]) for r in rows),
    )
    print(json.dumps(stats))
    if stats["missing"]:
        return 1
    if not (root / "summary.json").exists():
        write(root / "summary.json", stats)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--panel", choices=("old", "new"), required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--jobs", type=int, choices=range(1, 13), default=6)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if not args.source and not (args.baseline and args.panel == "new"):
        parser.error("--source required for shared neutral displays")
    raise SystemExit(asyncio.run(live(args)))
