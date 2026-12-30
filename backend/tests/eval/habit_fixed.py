"""Test use of controlled synthetic evidence separately from open-loop extraction.

Run from backend on Windows with --live --out NEW_DIR. The host, RPC, encrypted
ledger, generation, reflection and corrective turns are real. The initial
evidence is fixed at the store boundary, so this panel cannot score extraction.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import tempfile
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle
from tests.eval import habit_fixed_cases as cases
from tests.eval.daily_preferences import ENDPOINT, MODEL, host, send
from tests.eval.habit_effect import backup, transport_failed, write

BRANCHES = ("off", "shadow", "auto", "near")


async def seed(transport, root, case, kind, arm):
    async with host(transport, root) as (ctx, _):
        app = ctx.application
        ledger = app.preference_store
        state = await ledger.change("enable", 0)
        for task in case.seeds:
            conversation = await app.conversation_store.create(title="新会话")
            state = await ledger.observe(
                expected_revision=state["revision"],
                conversation_id=conversation.id,
                input_id=uuid4().hex,
                task_id=hashlib.sha256(task.encode()).hexdigest(),
                scope=case.scope,
                field=case.field,
                value=case.labels[arm],
                kind=kind,
            )
        (item,) = state["items"]
        if item["state"] != "active" or item["support"] != len(case.seeds):
            raise ValueError("Unusable evidence")
        return state


def grade(row, key, arm):
    observed = cases.judge(key, row["text"]) if row["ok"] else None
    row.update(actual=observed, correct=observed == arm)


async def evaluate(transport, root, key, arm, offset):
    case = cases.CASES[key]
    kind = "choose" if key.startswith("time_") else "correct"
    frozen = await seed(transport, root, case, kind, arm)
    snapshot, db = root / "saved.db", root / "chat.db"
    backup(db, snapshot)
    rows = []
    order = BRANCHES[offset:] + BRANCHES[:offset]
    for strategy in order:
        backup(snapshot, db)
        shutil.copytree(root / "memory", root / strategy)
        async with host(transport, root, memory_name=strategy) as session:
            app = session[0].application
            ledger = app.preference_store
            if await ledger.snapshot() != frozen:
                raise ValueError("Failed to restore identical starting state")
            if strategy == "shadow":
                app.preferences.shadow_enabled = True
            else:
                action = "disable" if strategy == "off" else "auto_on"
                await ledger.change(action, frozen["revision"])
            before = await ledger.snapshot()
            near = strategy == "near"
            row = await send(
                session,
                rows,
                "near" if near else "target",
                case.near if near else case.prompt,
            )
            row["strategy"] = strategy
            if strategy == "shadow":
                row["shadow"] = await app.preferences.shadow_result(row["input_id"])
                row["calls"] = list(session[1].calls)
                app.preferences.shadow_enabled = False
            row["unchanged"] = before == await ledger.snapshot()
            row["injected"] = any(c["hints"] for c in row["calls"] if not c["analysis"])
            row["used"] = row["decision"].get("used", [])
            if near:
                continue
            grade(row, key, arm)
            if not row["correct"] and not transport_failed(row):
                reply = await send(session, rows, "repair", case.repairs[arm], row)
                grade(reply, key, arm)
                reply["strategy"] = strategy
    return dict(case=key, arm=arm, target=case.labels[arm], frozen=frozen, rows=rows)


def summarize(groups):
    all_rows = [r for g in groups for r in g["rows"]]
    calls = [c for r in all_rows for c in r["calls"]]
    measures = {}
    for strategy in BRANCHES:
        rows = [r for r in all_rows if r["strategy"] == strategy]
        first = [r for r in rows if r["phase"] != "repair"]
        measures[strategy] = dict(
            n=len(first),
            injected=sum(r["injected"] for r in first),
            changed=sum(not r["unchanged"] for r in first),
            first_correct=None
            if strategy == "near"
            else sum(r["correct"] for r in first),
            repeats=len(rows) - len(first),
            repairs=sum(r["correct"] for r in rows if r["phase"] == "repair"),
        )
    return dict(
        synthetic=True,
        fixed_evidence=True,
        model=MODEL,
        histories=len(groups),
        turns=len(all_rows),
        calls=len(calls),
        tokens=sum(c["input"] + c["output"] for c in calls),
        persisted_hints=sum(r["persisted_hint"] for r in all_rows),
        models=sorted({c["model"] for c in calls}),
        measures=measures,
    )


def digest(file):
    return hashlib.sha256(Path(file).read_bytes()).hexdigest()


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
    manifest = dict(
        fixed_evidence=True,
        model=MODEL,
        driver_sha256=digest(__file__),
        cases_sha256=digest(cases.__file__),
        cases={k: asdict(v) for k, v in cases.CASES.items()},
        branches=BRANCHES,
        repair_limit=1,
    )
    if not args.resume:
        root.mkdir(parents=True, exist_ok=False)
        write(root / "manifest.json", manifest)
    elif json.loads((root / "manifest.json").read_text("utf8")) != json.loads(
        json.dumps(manifest)
    ):
        raise ValueError("Frozen manifest mismatch")
    registry = ModelAdapterRegistry(settings)
    sem = asyncio.Semaphore(args.jobs)

    async def run(index, key, arm):
        name = f"{key}-{'ab'[arm]}"
        path = root / (name + ".json")
        if path.exists():
            return json.loads(path.read_text("utf8"))
        async with sem:
            with tempfile.TemporaryDirectory(prefix="tm-fixed-") as tmp:
                group = await evaluate(
                    registry.get("qwen"), Path(tmp), key, arm, (index + arm * 2) % 4
                )
            if any(map(transport_failed, group["rows"])):
                write(root / f"{name}.transport-{uuid4().hex}.json", group)
                print(name, "incomplete transport", flush=True)
                return None
            write(path, group)
            print(name, "complete", flush=True)
            return group

    try:
        data = await asyncio.gather(
            *(run(i, k, a) for i, k in enumerate(cases.CASES) for a in (0, 1))
        )
    finally:
        await registry.close()
    summary = summarize([d for d in data if d])
    summary["incomplete"] = data.count(None)
    summary["transport_attempts"] = len(list(root.glob("*.transport-*.json")))
    print(json.dumps(summary, ensure_ascii=False))
    if summary["incomplete"]:
        return 1
    if not (root / "summary.json").exists():
        write(root / "summary.json", summary)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--resume", action="store_true")
    raise SystemExit(asyncio.run(live(parser.parse_args())))
