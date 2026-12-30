"""Controlled negative probes on frozen v4 cases. No history extraction score.

CLI uses the configured loopback model. A caller with a configured local model
adapter can await study(transport, out, jobs, resume, model) directly.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from app.memory.preferences import policy, service, signals, store
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from tests.eval import daily_preferences, habit_fixed, habit_v4_cases, habit_v4_run
from tests.eval.daily_preferences import host
from tests.eval.habit_effect import backup, transport_failed, write


async def measured_turn(session, rows, phase, prompt):
    """Count the actual attributes classifier, excluding unrelated analysis."""
    audit = session[1]
    original = audit.complete

    async def instrument(request):
        index = len(audit.calls)
        matching = any(
            m.name == "taskmind_preference_analysis" and m.content == policy._ATTRIBUTES
            for m in request.messages
        )
        try:
            return await original(request)
        finally:
            if len(audit.calls) > index:
                audit.calls[index]["scope_match"] = matching

    audit.complete = instrument
    try:
        row = await habit_v4_run.turn(session, rows, "v4", phase, prompt)
    finally:
        audit.complete = original
    matcher = [c for c in row["calls"] if c.get("scope_match")]
    row["eligible"] = policy.eligible(prompt)
    row["entered_match"] = bool(matcher)
    row["matcher_calls"] = len(matcher)
    row["matcher_returned"] = any("model" in c for c in matcher)
    row["match_reasons"] = [
        d["reason"] for d in row["diagnostics"] if d["stage"] == "match"
    ]
    return row


async def evaluate(transport, root, key, arm):
    case = habit_v4_cases.CASES[key]
    frozen = await habit_fixed.seed(
        transport, root, case, "choose" if case.choice else "correct", arm
    )
    (item,) = frozen["items"]
    if not (
        item["source"] == "inferred"
        and item["state"] == "active"
        and item["value"] == case.labels[arm]
        and "L2b" in item["strategies"]
    ):
        raise ValueError("Expected an active, inferred and qualified preference")
    saved, db = root / "frozen.db", root / "chat.db"
    backup(db, saved)
    rows = []
    # Restore the encrypted database at its original path. Neither the first
    # reply nor any background ordinary-memory update reaches the other branch.
    for n, prompt in enumerate(case.near):
        phase = f"near{n}"
        backup(saved, db)
        shutil.copytree(root / "memory", root / phase)
        async with host(transport, root, memory_name=phase) as session:
            app = session[0].application
            app.preferences.attribute_matching = True
            ledger = app.preference_store
            if await ledger.snapshot() != frozen:
                raise RuntimeError("Failed to restore the frozen evidence")
            before = await ledger.change("auto_on", frozen["revision"])
            if not before["auto_apply"]:
                raise RuntimeError("Automatic preference use was not enabled")
            row = await measured_turn(session, rows, phase, prompt)
            row["unchanged"] = before == await ledger.snapshot()
    if len({r["conversation_id"] for r in rows}) != 2:
        raise RuntimeError("The probes must be independent chats")
    return dict(
        panel="new",
        case=key,
        choice=case.choice,
        arm=arm,
        target=case.labels[arm],
        frozen=frozen,
        rows=rows,
    )


def measures(rows):
    eligible = sum(r["eligible"] for r in rows)
    entered = sum(r["entered_match"] for r in rows)
    adopted = sum(bool(r["used"]) and r["injected"] for r in rows)
    return dict(
        n=len(rows),
        eligible=eligible,
        excluded_by_policy=len(rows) - eligible,
        entered_match=entered,
        matcher_returned=sum(r["matcher_returned"] for r in rows),
        eligible_without_match=sum(
            r["eligible"] and not r["entered_match"] for r in rows
        ),
        used=sum(bool(r["used"]) for r in rows),
        injected=sum(r["injected"] for r in rows),
        injected_among_eligible=sum(r["injected"] and r["eligible"] for r in rows),
        injected_among_matched=sum(r["injected"] and r["entered_match"] for r in rows),
        adopted=adopted,
        unchanged=sum(r["unchanged"] for r in rows),
        persisted_hints=sum(r["persisted_hint"] for r in rows),
        completed=sum(r["ok"] for r in rows),
        decision_status=dict(Counter(r["decision"]["status"] for r in rows)),
        match_reasons=dict(
            Counter(reason for r in rows for reason in r["match_reasons"])
        ),
    )


def summarize(groups, model):
    rows = [r for g in groups for r in g["rows"]]
    calls = [c for r in rows for c in r["calls"]]
    issues = [
        dict(case=g["case"], arm=g["arm"], phase=r["phase"])
        for g in groups
        for r in g["rows"]
        if r["injected"]
        or r["used"]
        or not r["unchanged"]
        or r["persisted_hint"]
        or not r["ok"]
        or r["decision"]["status"] == "error"
    ]
    return dict(
        model=model,
        observed_models=sorted({c["model"] for c in calls if c.get("model")}),
        synthetic=True,
        fixed_evidence=True,
        histories=len(groups),
        turns=len(rows),
        calls=len(calls),
        matcher_calls=sum(r["matcher_calls"] for r in rows),
        tokens=sum(c["input"] + c["output"] for c in calls)
        if all(
            c.get("input") is not None and c.get("output") is not None for c in calls
        )
        else None,
        measures=measures(rows),
        by_kind={
            name: measures(
                [r for g in groups if g["choice"] == choice for r in g["rows"]]
            )
            for choice, name in ((True, "choice"), (False, "correct"))
        },
        by_phase={
            p: measures([r for r in rows if r["phase"] == p])
            for p in ("near0", "near1")
        },
        review=issues,
    )


def manifest(model):
    modules = (
        daily_preferences,
        habit_fixed,
        habit_v4_cases,
        habit_v4_run,
        policy,
        signals,
        service,
        store,
    )
    return dict(
        synthetic=True,
        model=model,
        driver_sha256=habit_fixed.digest(__file__),
        sha256={m.__name__: habit_fixed.digest(m.__file__) for m in modules},
        histories=len(habit_v4_cases.CASES) * 2,
        probes_per_history=2,
    )


def load_complete(path, key, arm):
    g = json.loads(path.read_text("utf8"))
    case = habit_v4_cases.CASES[key]
    if (
        g["case"] != key
        or g["arm"] != arm
        or g["target"] != case.labels[arm]
        or [r["prompt"] for r in g["rows"]] != list(case.near)
        or [r["phase"] for r in g["rows"]] != ["near0", "near1"]
        or any(map(transport_failed, g["rows"]))
    ):
        raise ValueError(f"Invalid scope result: {path.name}")
    return g


async def study(transport, out: Path, jobs: int, resume: bool, model: str) -> dict:
    """Use a caller-owned adapter in a dedicated evaluation process."""
    if jobs < 1 or not model.strip():
        raise ValueError("Specify a positive job count and a model")
    ref = manifest(model)
    if resume:
        if json.loads((out / "manifest.json").read_text("utf8")) != ref:
            raise ValueError("Frozen scope manifest differs")
    else:
        out.mkdir(parents=True, exist_ok=False)
        write(out / "manifest.json", ref)
    limit = asyncio.Semaphore(jobs)

    async def run(key, arm):
        name = f"new_{key}-{'ab'[arm]}"
        path = out / f"{name}.json"
        if path.exists():
            return load_complete(path, key, arm)
        async with limit:
            with tempfile.TemporaryDirectory(prefix="tm-scope-") as tmp:
                g = await evaluate(transport, Path(tmp), key, arm)
            if any(map(transport_failed, g["rows"])):
                write(out / f"{name}.transport-{uuid4().hex}.json", g)
                print(name, "transport failed", flush=True)
                return None
            write(path, g)
            print(name, "complete", flush=True)
            return g

    # daily_preferences.host uses this module constant both for generation
    # and for preference analysis. Keep the adapter and the audit model aligned.
    with patch.object(daily_preferences, "MODEL", model):
        async with asyncio.TaskGroup() as tasks:
            pending = {
                f"{key}-{'ab'[a]}": tasks.create_task(run(key, a))
                for key in habit_v4_cases.CASES
                for a in (0, 1)
            }
    data = [t.result() for t in pending.values() if t.result() is not None]
    result = summarize(data, model)
    result["incomplete"] = [name for name, t in pending.items() if t.result() is None]
    result["transport_attempts"] = len(list(out.glob("*.transport-*.json")))
    summary = out / "summary.json"
    if summary.exists():
        if json.loads(summary.read_text("utf8")) == result:
            return result
        summary.rename(out / f"partial-{uuid4().hex}.json")
    write(summary, result)
    return result


async def live(args):
    settings = load_effective_model_configuration().settings.model_copy(
        update={"model_max_retries": 0}
    )
    config = settings.provider_config(args.provider)
    if urlsplit(config.base_url or "").hostname not in (
        "127.0.0.1",
        "localhost",
        "::1",
    ):
        raise ValueError("This CLI expects a configured local model endpoint")
    registry = ModelAdapterRegistry(settings)
    try:
        result = await study(
            registry.get(args.provider), args.out, args.jobs, args.resume, config.model
        )
    finally:
        await registry.close()
    print(json.dumps(result, ensure_ascii=False))
    return int(bool(result["incomplete"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--provider", default="qwen")
    parser.add_argument("--resume", action="store_true")
    raise SystemExit(asyncio.run(live(parser.parse_args())))
