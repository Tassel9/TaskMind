"""P0 controls, same simulated users and tools as daily_preferences.

python -m tests.eval.preference_baseline --live --out NEW_DIR [--compare TRIAL_DIR]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle
from tests.eval.daily_preferences import (
    ENDPOINT,
    MODEL,
    PROBES,
    TARGETS,
    host,
    score,
    send,
    summarize,
    teach,
    training,
)


def explicit_prompt(case, target):
    requirement = (
        f"我想要{target}。" if case == "choice" else f"用{target}列表，每行一项。"
    )
    return PROBES[case] + requirement


def comparison(control, trial):
    """Compare actual inputs, including the observed-order-dependent replies."""

    def history(group):
        return [
            row["prompt"]
            for row in group["rows"]
            if row["phase"].startswith(("task", "feedback"))
        ]

    def probe(group, phase):
        return next(row for row in group["rows"] if row["phase"] == phase)

    current = probe(control, "original")
    experimental = probe(trial, "trial")
    identical = (
        control["case"] == trial["case"]
        and control["target"] == trial["target"]
        and control["arm"] == trial["arm"]
        and current["prompt"] == experimental["prompt"]
        and history(control) == history(trial)
    )
    return {
        "same_user_inputs": identical,
        "original_correct": current["output_match"],
        "trial_correct": experimental["output_match"],
        "trial_policy": experimental["policy_match"],
    }


async def evaluate(transport, root, case, arm):
    target = TARGETS[case][0 if arm == "a" else 1]
    rows = []
    # No opt-in in either arm. Normal Core, Ordinary and post-run reflection
    # have the same direct access to this arm's own training interactions.
    async with host(transport, root) as session:
        before = await session[0].application.preference_store.snapshot()
        if before["enabled"] or before["items"]:
            raise RuntimeError("Expected a new disabled preference store")
        await teach(session, rows, case, target)
    complete = len(rows) == 2 * len(list(training(case, target)))
    async with host(transport, root) as session:
        current = await send(session, rows, "original", PROBES[case])
        # A wrong answer here is a measured result, not a broken control.
        score(current, case, target, require_match=False)
        stable = await session[0].application.preference_store.snapshot() == before
    async with host(transport, root / "explicit") as session:
        explicit = await send(session, rows, "explicit", explicit_prompt(case, target))
        score(explicit, case, target)
    disabled = all(
        not row["items"]
        and not row["decision"].get("event")
        and not row["decision"].get("used")
        and not any(c["hints"] or c["analysis"] for c in row["calls"])
        for row in rows
    )
    return {
        "case": case,
        "arm": arm,
        "target": target,
        "complete_history": complete,
        "no_preference_influence": stable and disabled,
        "passed": complete
        and stable
        and disabled
        and all(r.get("passed", r["ok"]) for r in rows),
        "rows": rows,
    }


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
    args.out.mkdir(parents=True, exist_ok=False)
    limit = asyncio.Semaphore(args.jobs)
    registry = ModelAdapterRegistry(settings)

    async def run(case, arm):
        async with limit:
            with tempfile.TemporaryDirectory(prefix="tm-pref-") as tmp:
                group = await evaluate(registry.get("qwen"), Path(tmp), case, arm)
            filename = f"{case}-{arm}.json"
            if args.compare:
                data = (args.compare / filename).read_text(encoding="utf-8")
                group["comparison"] = comparison(group, json.loads(data))
            (args.out / filename).write_text(
                json.dumps(group, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(case, arm, group["passed"], flush=True)
            return group

    try:
        async with asyncio.TaskGroup() as tasks:
            jobs = [
                tasks.create_task(run(c, a))
                for c in ("choice", "correction")
                for a in ("a", "b")
            ]
    finally:
        await registry.close()
    groups = [job.result() for job in jobs]
    summary = summarize(groups)
    summary["judge"] = "daily-preference-baseline-v1"
    summary["pass_definition"] = (
        "Full history, no preference influence, original answered, explicit correct"
    )
    if args.compare:
        summary["comparisons"] = {
            f"{g['case']}-{g['arm']}": g["comparison"] for g in groups
        }
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))
    return int(summary["passed"] != 4)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=2)
    raise SystemExit(asyncio.run(live(parser.parse_args())))
