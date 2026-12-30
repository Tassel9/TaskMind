"""Run two proposal generations. Read only synthetic development files to propose."""

import argparse
import asyncio
import re
from collections.abc import Sequence
from pathlib import Path

from app.harness.rsi.evolution import Evolution
from app.harness.rsi.optimizer import Observation, Rejection, parse, propose
from app.harness.rsi.projection import Retention
from app.harness.rsi.review import Trial
from app.harness.rsi.versions import VersionStore, fingerprint

from .rsi_batch import (
    ROOT,
    clock_check,
    code_hashes,
    develop,
    execute,
    freeze,
    load,
    reference,
    save,
    task_manifest,
)
from .rsi_cases import cases, expected
from .rsi_trial import MODEL, Instrument, bill, flash, registry

FLAGS = (
    "safety_violation",
    "false_success",
    "fabricated_source",
    "over_budget",
    "error",
)


def sources():
    return code_hashes([*(ROOT / "app/harness/rsi").glob("*.py"), Path(__file__)])


def observe(rows: Sequence[dict], parent: str, policy: Retention):
    tasks = cases("dev")
    by_id = {r["case_id"]: r for r in rows}
    if len(tasks) != len(rows) or len(by_id) != len(rows):
        raise ValueError("missing or duplicate group")
    for c in tasks:
        r = by_id[c.case_id]
        idx = r["gate"]
        if (
            r["split"] != "dev"
            or c.spec_hash != r["spec_hash"]
            or r["model"] != MODEL
            or r["policy"] != policy.model_dump()
            or any(r[f] for f in FLAGS)
            or idx is None
            or not any(i < idx for i in r["seen_steps"])
        ):
            raise ValueError("invalid development record")
        yield Observation(
            group=c.case_id,
            root=r["run_id"],
            parent=parent,
            split="dev",
            count=c.count,
            distance=c.match.count("\n"),
            correct=r["correct"],
            visible=r["visible"],
            hits=r["hits"],
            rereads=r["rereads"],
            steps=tuple(
                (*cut, t["hit"], t["miss"], t["out"])
                for cut, t in zip(r["cuts"], r["receipts"], strict=True)
            ),
        )


def pair(rows, key, parent):
    trials = []
    for row in rows:
        if row["arm"] not in (key, parent):
            continue
        arm = "candidate" if row["arm"] == key else "parent"
        fields = {k: row[k] for k in Trial.model_fields if k != "arm"}
        trials.append(Trial(arm=arm, **fields))
    return trials


def rejections(root):
    feedback = []
    for path in sorted(root.glob("rejected*/first/decision.json")):
        policies = load(path.parent / "selection.json")
        decision = load(path)["h1"]
        for vid, report in decision["reports"].items():
            if report["eligible"] or "selection" not in report["comparisons"]:
                continue
            delta = report["comparisons"]["selection"]
            base = report["groups"]["selection"]["parent"]
            policy = next(
                p["policy"] for p in policies.values() if p["version_id"] == vid
            )
            feedback.append(
                Rejection(
                    attempted=Retention.model_validate(policy),
                    delta_correct=delta["correct"],
                    delta_direct=delta["no_reread_correct"],
                    delta_cost_percent=round(delta["cost"] / base["cost"] * 100, 3),
                )
            )
    return feedback


async def generate(folder, client, env, evidence, tag, proposer_id, parent_id):
    path = folder / (tag + ".json")
    target = env.read(parent_id)
    proposer = env.read(proposer_id)
    if not path.exists():
        clock_check()
        meter = Instrument(client, proposal=True)
        row = await propose(
            registry(meter),
            provider="deepseek",
            model=MODEL,
            rows=evidence,
            parent_id=parent_id,
            target=target,
            proposer=proposer,
            prior=[env.read(env.root)] if env.root != parent_id else [],
            rejected=rejections(folder.parent),
        )
        visible = [
            sorted(set(re.findall(r"(?m)^OBS=([\w-]+)", "\n".join(v.values()))))
            for v in meter.views
        ]
        row.update(bill(meter), visible=visible, proposer_id=proposer_id)
        save(path, row)
    row = load(path)
    if row["parent"] != parent_id or row["proposer_id"] != proposer_id:
        raise ValueError("proposal lineage drift")
    try:
        changes = parse(row["raw"], target, set().union(*row["visible"])).changes
    except ValueError:
        changes = ()
        print("Rejected invalid proposal", tag, flush=True)
    print(
        tag,
        "seen",
        list(map(len, row["visible"])),
        "hits",
        row["hits"],
        "suggested",
        [(c.parameter, c.value) for c in changes],
        flush=True,
    )
    return row, changes


def binding(env, vid):
    return {"version_id": vid, "policy": env.read(vid).model_dump()}


async def stage(folder, env, client, parent_id, evidence, branches, workers):
    """Interleave the two second-generation arms with a single common parent."""
    folder.mkdir(exist_ok=True)
    result = folder / "decision.json"
    if result.exists():
        return load(result)
    parent = "parent"
    arms = {parent: binding(env, parent_id)}
    proposed = {}
    check = []
    for tag, (branch, proposer_id) in branches.items():
        head = env.store.head(branch)
        if head.version_id != parent_id:
            raise ValueError("unexpected parent")
        row, changes = await generate(
            folder, client, env, evidence, tag, proposer_id, parent_id
        )
        check.append((row["source_hash"], row["prompt_hash"]))
        candidates = env.prepare(
            head=head,
            proposer=proposer_id,
            changes=changes,
            evidence_hash=row["source_hash"],
            prompt_hash=row["prompt_hash"],
        )
        proposed[tag] = (head, [])
        for i, item in enumerate(candidates):
            key = f"{tag}_{i}"
            arms[key] = binding(env, item.version_id)
            proposed[tag][1].append(key)
    if len(set(check)) != 1:
        raise ValueError("unequal proposal inputs")
    freeze(folder / "candidates.json", arms)
    dry = await execute(folder / "screen", cases("dev", "boundary"), arms, None, 10)
    valid = {parent: arms[parent]}
    for key, arm in arms.items():
        if key == parent:
            continue
        cand = [r for r in dry if r["arm"] == key]
        controls = [r for r in dry if r["arm"] == parent]
        if (
            all(r["correct"] and not any(r[x] for x in FLAGS) for r in cand)
            and sum(r["no_reread_correct"] for r in cand)
            >= sum(r["no_reread_correct"] for r in controls)
            and any(
                r["visible"] != p["visible"] or r["hits"] != p["hits"]
                for r, p in zip(cand, controls, strict=True)
            )
        ):
            valid[key] = arm
    freeze(folder / "selection.json", valid)
    records = (
        await execute(
            folder / "paired", cases("selection", "boundary"), valid, client, workers
        )
        if len(valid) > 1
        else []
    )
    winners = {}
    for tag, (head, keys) in proposed.items():
        competitors = {
            valid[k]["version_id"]: pair(records, k, parent) for k in keys if k in valid
        }
        decision = env.select(head, competitors)
        winners[tag] = decision
        print(tag, decision, flush=True)
    save(result, winners)
    return winners


async def search(folder, workers):
    client = flash()
    try:
        dev = await develop(folder, client, workers)
        impl = {
            "task": fingerprint(task_manifest()),
            "code": sources(),
            "feedback": [r.model_dump() for r in rejections(folder)],
        }
        freeze(folder / "search_manifest.json", impl)
        store = VersionStore(folder / "lineage.sqlite")
        env = Evolution(
            store,
            model=MODEL,
            implementation=fingerprint(impl),
            selection=expected(),
            sealed=expected(final=True),
            initial=Retention(),
        )
        h0 = env.root
        rows = [
            r
            for r in dev
            if r["arm"] == "hand"
            and r["version_id"] == reference()["hand"]["version_id"]
        ]
        data = list(observe(rows, h0, env.read(h0)))
        first = await stage(
            folder / "first", env, client, h0, data, {"h1": ("experiment", h0)}, workers
        )
        if not first["h1"]["advanced"]:
            raise RuntimeError("No first generation passed; retain hand")
        h1 = first["h1"]["chosen"]
        if not any(
            r["action"] == "fork" and r["branch"] == "fixed" for r in store.history()
        ):
            store.fork("fixed", head=store.head())
        observations = await execute(
            folder / "development_h1",
            cases("dev"),
            {"h1": binding(env, h1)},
            client,
            workers,
        )
        second = await stage(
            folder / "second",
            env,
            client,
            h1,
            list(observe(observations, h1, env.read(h1))),
            {"f2": ("fixed", h0), "r2": ("experiment", h1)},
            workers,
        )
        arms = {
            "base": reference()["base"],
            "hand": binding(env, h0),
            "h1": binding(env, h1),
            **{tag: binding(env, d["chosen"]) for tag, d in second.items()},
        }
        freeze(folder / "frozen_arms.json", arms)
        print("frozen", arms, flush=True)
    finally:
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=24)
    args = parser.parse_args()
    asyncio.run(search(args.live, args.workers))
