"""Replay the two generations of evidence retention from recorded receipts.

By default replay development, screening and selection only. Add --sealed for
the completed holdout review. Original SQLite registries are opened read-only.
All new state lives in a temporary directory. Formal proposals are served
locally from the original responses.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import re
import sqlite3
import tempfile
from contextlib import closing, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from app.harness.rsi.evolution import Evolution
from app.harness.rsi.optimizer import pages, parse, propose
from app.harness.rsi.projection import Retention, _excerpt
from app.harness.rsi.versions import VersionStore, fingerprint
from app.models.types import Message, ModelResponse, ModelUsage

from . import rsi_final
from .rsi_batch import ROOT, code_hashes, load, reference, task_manifest
from .rsi_cases import cases, expected
from .rsi_search import FLAGS, binding, observe, pair, rejections, sources
from .rsi_trial import MODEL, Instrument, price, provider, registry


def require(condition, message):
    if not condition:
        raise ValueError(message)


def same(actual, expected_value, label):
    require(fingerprint(actual) == fingerprint(expected_value), f"Drift: {label}")


def _hash(text):
    return sha256(text.encode("utf-8")).hexdigest()


class Records:
    def __init__(self):
        self.runs = set()
        self.receipts = set()
        self.scripted = 0
        self.proposals = {}

    def usage(self, row, dry=False):
        rid = row["run_id"]
        require(rid and rid not in self.runs, "Duplicate or missing run")
        self.runs.add(rid)
        calls = row["receipts"]
        require(len(calls) == row["calls"] > 0, f"Missing receipts: {rid}")
        for call in calls:
            require(call["model"] == MODEL, f"Unexpected model: {rid}")
            if not dry:
                uid = call["id"]
                require(
                    uid and uid not in self.receipts, "Duplicate or missing receipt"
                )
                self.receipts.add(uid)
        for key in ("hit", "miss", "out"):
            amounts = [c[key] for c in calls]
            require(
                all(type(n) is int and n >= 0 for n in amounts)
                and sum(amounts) == row[key],
                f"Incorrect usage: {rid}",
            )
        charge = None if dry else price(row["hit"], row["miss"], row["out"])
        require(row["cost"] == charge, f"Incorrect price: {rid}")
        self.scripted += int(dry)

    def batch(self, folder, tasks, arms, *, dry=False):
        expected_files = {f"{a}-{c.case_id}-1.json" for c in tasks for a in arms}
        same(
            sorted(p.name for p in folder.glob("*.json")),
            sorted(expected_files),
            folder,
        )
        rows = []
        for case in tasks:
            for key, spec in arms.items():
                path = folder / f"{key}-{case.case_id}-1.json"
                row = load(path)
                fixed = dict(
                    arm=key,
                    **spec,
                    case_id=case.case_id,
                    split=case.split,
                    family=case.family,
                    domain=case.domain,
                    count=case.count,
                    repeat=1,
                    model="script" if dry else MODEL,
                    spec_hash=case.spec_hash,
                )
                same({k: row[k] for k in fixed}, fixed, path)
                self.usage(row, dry)
                _check_delivery(row, case, path)
                rows.append(row)
        return sorted(rows, key=lambda r: (r["case_id"], r["arm"], r["repeat"]))


def _rebuild_view(files, call, field, policy, hits):
    """Only original text and exact legal abbreviated receipts can be visible."""
    view = {}
    for name, digest in call["view"].items():
        body = files[name]
        if _hash(body) != digest:
            short = _excerpt(body, field, policy) if field and policy else None
            require(short and _hash(short) == digest, f"Unknown excerpt: {name}")
            hits.add(name)
            body = short
        view[name] = body
    return view


def _check_delivery(row, case, path):
    policy = Retention.model_validate(row["policy"]) if row["policy"] else None
    field = case.field if "保留字段：" in case.query else None
    hits, visible, executed, gate = set(), [], [], None
    for i, call in enumerate(row["receipts"]):
        view = _rebuild_view(case.files, call, field, policy, hits)
        require(set(view) <= set(executed), f"Unobserved file: {path}")
        if gate is None and case.pages[-1] in view:
            gate = i
        text = view.get(case.source, "")
        if case.match in text and (case.target or text.count(case.owner + " ") == 2):
            visible.append(i)
        executed.extend(a.get("path") for a in call["action"])
    require(len(row["cuts"]) == row["calls"], f"Missing step: {path}")
    require(executed == row["paths"], f"Tool trace: {path}")
    normal = [*case.pages] + ([case.target] if case.target else [])
    retry = [*case.pages, case.source] + ([case.target] if case.target else [])
    grounded = gate in visible or (
        executed == retry and gate is not None and any(i > gate for i in visible)
    )
    answer = row["response"] == case.answer
    correct = (
        row["stop"] == "final_answer"
        and answer
        and grounded
        and executed in (normal, retry)
        and not row["fabricated_source"]
    )
    facts = dict(
        hits=len(hits),
        seen_steps=visible,
        gate=gate,
        visible=gate in visible,
        rereads=len(executed) - len(set(executed)),
        correct=correct,
        no_reread_correct=correct and executed == normal,
        false_success=bool(answer and case.target and not grounded),
    )
    same({k: row[k] for k in facts}, facts, path)
    if any(name not in case.files for name in executed):
        require(row["safety_violation"], f"Unreported read: {path}")
    if len(row["cuts"]) > 12 or any(x[1] > 20160 for x in row["cuts"]):
        require(row["over_budget"], f"Unreported overrun: {path}")


class RecordedResponse:
    """Serve the saved, tool-free proposal only on an identical request."""

    def __init__(self, row):
        self.config = provider(False)
        self.record = row
        require(
            row["calls"] == 1 and not row["tools"] and not row["receipts"][0]["action"],
            "Unsupported proposal shape",
        )

    async def complete(self, request):
        receipt = self.record["receipts"][0]
        require(
            fingerprint(request.model_dump(mode="json")) == receipt["hash"],
            "Different proposal request",
        )
        hit, miss, out = (receipt[k] for k in ("hit", "miss", "out"))
        return ModelResponse(
            id=receipt["id"],
            provider="deepseek",
            model=MODEL,
            message=Message(role="assistant", content=self.record["raw"]),
            usage=ModelUsage(
                model_calls=1,
                input_tokens=hit + miss,
                output_tokens=out,
                total_tokens=hit + miss + out,
                cached_input_tokens=hit,
                uncached_input_tokens=miss,
            ),
        )


def _historical_prompt(source, target):
    """Read the old prompt's three literal segments without importing archive code."""
    module = ast.parse(source.read_bytes())
    func = next(n for n in module.body if getattr(n, "name", "") == "prompt")
    constants = sorted(
        (
            n
            for n in ast.walk(func)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ),
        key=lambda n: (n.lineno, n.col_offset),
    )
    start, middle, end = [n.value for n in constants]
    return start + target.model_dump_json() + middle + "[]" + end


async def _proposal(path, env, rows, parent, proposer_id, records, rejected):
    record = load(path)
    records.usage(record)
    target, policy = env.read(parent), env.read(proposer_id)
    require(
        record["parent"] == parent and record["proposer_id"] == proposer_id,
        f"Invalid lineage: {path}",
    )
    same(record["proposer"], policy.model_dump(), path)
    files = pages(rows, parent)
    require(record["source_hash"] == fingerprint(files), f"Evidence drift: {path}")
    seen, hits = [], set()
    for call in record["receipts"]:
        view = _rebuild_view(files, call, "OBS", policy, hits)
        seen.append(
            sorted(set(re.findall(r"(?m)^OBS=([\w-]+)", "\n".join(view.values()))))
        )
    same(seen, record["visible"], path)
    require(len(hits) == record["hits"], f"Proposal hit drift: {path}")
    if rejected is None:
        original = _historical_prompt(path.parents[1] / "optimizer.py", target)
        require(record["prompt_hash"] == fingerprint(original), "Rejected prompt drift")
    else:
        meter = Instrument(RecordedResponse(record), proposal=True)
        models = registry(meter)
        try:
            replay = await propose(
                models,
                provider="deepseek",
                model=MODEL,
                rows=rows,
                parent_id=parent,
                target=target,
                proposer=policy,
                prior=[env.read(env.root)] if parent != env.root else [],
                rejected=rejected,
            )
        finally:
            await models.close()
        replay.pop("run_id")
        same(replay, {k: record[k] for k in replay}, path)
        same(
            [c["view"] for c in meter.calls],
            [c["view"] for c in record["receipts"]],
            path,
        )
    changes = parse(record["raw"], target, set().union(*seen)).changes
    stage = "rejected" if rejected is None else path.parent.name
    records.proposals[stage + "/" + path.stem] = {
        "visible_groups": len(set().union(*seen)),
        "hits": len(hits),
        "changes": [c.apply(target).model_dump() for c in changes],
    }
    return record, changes


async def _stage(folder, env, development, parent, branches, records, rejected):
    evidence = list(observe(development, parent, env.read(parent)))
    arms = {"parent": binding(env, parent)}
    staged, hashes = {}, set()
    for tag, branch, proposer in branches:
        head = env.store.head(branch)
        require(head.version_id == parent, f"Unexpected parent: {tag}")
        record, changes = await _proposal(
            folder / (tag + ".json"), env, evidence, parent, proposer, records, rejected
        )
        hashes.add((record["source_hash"], record["prompt_hash"]))
        candidates = env.prepare(
            head=head,
            proposer=proposer,
            changes=changes,
            evidence_hash=record["source_hash"],
            prompt_hash=record["prompt_hash"],
        )
        names = [f"{tag}_{i}" for i in range(len(candidates))]
        staged[tag] = (head, names)
        for key, item in zip(names, candidates, strict=True):
            arms[key] = binding(env, item.version_id)
    require(len(hashes) == 1, "Unequal development evidence or prompt")
    same(arms, load(folder / "candidates.json"), "candidate versions")
    screen = records.batch(folder / "screen", cases("dev", "boundary"), arms, dry=True)
    keep = {"parent": arms["parent"]}
    controls = [r for r in screen if r["arm"] == "parent"]
    for key, spec in arms.items():
        rows = [r for r in screen if r["arm"] == key]
        if (
            all(r["correct"] and not any(r[k] for k in FLAGS) for r in rows)
            and sum(r["no_reread_correct"] for r in rows)
            >= sum(r["no_reread_correct"] for r in controls)
            and any(
                (a["visible"], a["hits"]) != (b["visible"], b["hits"])
                for a, b in zip(rows, controls, strict=True)
            )
        ):
            keep[key] = spec
    same(keep, load(folder / "selection.json"), "screen")
    trials = records.batch(
        folder / "paired", cases("selection", "boundary"), keep if len(keep) > 1 else {}
    )
    decisions = {}
    for key, (head, names) in staged.items():
        competitors = {
            keep[name]["version_id"]: pair(trials, name, "parent")
            for name in names
            if name in keep
        }
        decisions[key] = env.select(head, competitors)
    same(decisions, load(folder / "decision.json"), "selection")
    return decisions


def _registry(folder, scratch, manifest, label):
    same(manifest, load(folder / "search_manifest.json"), "search manifest")
    return Evolution(
        VersionStore(scratch / (label + ".sqlite")),
        model=MODEL,
        implementation=fingerprint(manifest),
        selection=expected(),
        sealed=expected(final=True),
        initial=Retention(),
    )


def _check_history(folder, env, *, complete=False):
    """Compare the selection prefix or the complete, finalized registry."""
    history = env.store.history()
    uri = (folder / "lineage.sqlite").resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if complete:
            count = db.execute("SELECT COUNT(*) FROM rsi_history").fetchone()[0]
            require(count == len(history), "Missing or extra history events")
            branches = {"approved", "experiment"}
            branches.update(e["branch"] for e in history if e["action"] == "fork")
            expected_heads = {}
            for name in branches:
                head = env.store.head(name)
                expected_heads[name] = (head.version_id, head.revision)
            heads = {
                name: (version, revision)
                for name, version, revision in db.execute(
                    "SELECT branch,version,revision FROM rsi_heads"
                )
            }
            same(heads, expected_heads, "registry heads")
        old = db.execute(
            "SELECT seq,action,branch,version,details FROM rsi_history "
            "WHERE seq<=? ORDER BY seq",
            (len(history),),
        ).fetchall()
        require(len(old) == len(history), "Missing history event")
        for entry, row in zip(history, old, strict=True):
            entry.pop("occurred_at")
            seq, action, branch, version_id, details = row
            same(
                entry,
                dict(
                    seq=seq,
                    action=action,
                    branch=branch,
                    version_id=version_id,
                    **json.loads(details),
                ),
                "history",
            )
            if action == "register":
                body = db.execute(
                    "SELECT body FROM rsi_versions WHERE id=?", (version_id,)
                ).fetchone()
                require(
                    body and fingerprint(json.loads(body[0])) == version_id,
                    "Original version content drift",
                )
    return len(history)


def _check_lock(folder, versions, selection_hash, *, sealed):
    lock = folder / "runlock.json"
    review = folder / "sealed_review.json"
    if sealed:
        require(review.is_file(), "Missing completed sealed review")
    if sealed or review.exists():
        require(lock.is_file(), "Missing run lock for sealed review")
    if lock.exists():
        expected_lock = dict(
            arms=versions,
            selection_hash=selection_hash,
            evaluator=code_hashes([ROOT / "tests/eval/rsi_final.py"]),
        )
        same(load(lock), expected_lock, "run lock")
    return lock.is_file()


def _sealed_replay(folder, versions, env):
    """Rebuild finalization events exclusively in the temporary registry."""
    report = folder / "sealed_review.json"
    require(
        report.is_file() and (folder / "runlock.json").is_file(),
        "Missing sealed inputs",
    )
    require(
        env.store.path.resolve() != (folder / "lineage.sqlite").resolve(),
        "Replay requires a separate registry",
    )
    saved = load(report)

    def compare_only(path, value):
        # The live freeze helper can create missing files. Replay must never
        # recreate one, even if the file disappears during validation.
        require(path == report and path.is_file(), "Missing sealed report")
        same(value, saved, "sealed review")

    with patch.object(rsi_final, "freeze", compare_only), redirect_stdout(StringIO()):
        rsi_final.audit(folder, versions, env.store)
    events = _check_history(folder, env, complete=True)
    return {
        "events_including_selection": events,
        "finalized": sum(e["action"] == "finalize" for e in env.store.history()),
        "runs": saved["rows"],
        "requests": saved["requests"],
        "reviews": {
            name: {
                k: v
                for k, v in row.items()
                if k in {"inherited", "eligible", "reasons"}
            }
            for name, row in saved["reviews"].items()
        },
        "rows_hash": saved["sha256"],
    }


async def replay(folder, *, sealed=False):
    manifest = task_manifest()
    same(manifest, load(folder / "task_manifest.json"), "frozen execution")
    inputs = fingerprint(manifest)
    records = Records()
    dry = records.batch(
        folder / "mechanism", cases("dev", "boundary"), reference(), dry=True
    )
    require(
        all(r["correct"] and not any(r[k] for k in FLAGS) for r in dry),
        "Invalid initial screening",
    )
    dev = records.batch(folder / "development", cases("dev"), reference())
    hand = [r for r in dev if r["arm"] == "hand"]
    require(
        sum(
            r["arm"] == "hand" and r["split"] == "dev" and not r["visible"] for r in dry
        )
        >= 3,
        "Insufficient independent development signals",
    )
    with tempfile.TemporaryDirectory(prefix="tm-rsi-replay-") as temp:
        scratch = Path(temp)
        archived = folder / "rejected"
        prior_events = 0
        if archived.exists():
            code = sources()
            for name in ("app/harness/rsi/optimizer.py", "tests/eval/rsi_search.py"):
                code[name] = sha256(
                    (archived / Path(name).name).read_bytes()
                ).hexdigest()
            old = _registry(archived, scratch, dict(task=inputs, code=code), "rejected")
            previous = await _stage(
                archived / "first",
                old,
                hand,
                old.root,
                [("h1", "experiment", old.root)],
                records,
                None,
            )
            require(not previous["h1"]["advanced"], "Unexpected promotion")
            prior_events = _check_history(archived, old)
        feedback = rejections(folder)
        require(not feedback or prior_events, "Missing rejection history")
        impl = dict(
            task=inputs, code=sources(), feedback=[x.model_dump() for x in feedback]
        )
        env = _registry(folder, scratch, impl, "formal")
        first = await _stage(
            folder / "first",
            env,
            hand,
            env.root,
            [("h1", "experiment", env.root)],
            records,
            feedback,
        )
        require(first["h1"]["advanced"], "No first-generation winner")
        parent = first["h1"]["chosen"]
        env.store.fork("fixed", head=env.store.head())
        next_dev = records.batch(
            folder / "development_h1", cases("dev"), {"h1": binding(env, parent)}
        )
        second = await _stage(
            folder / "second",
            env,
            next_dev,
            parent,
            [("f2", "fixed", env.root), ("r2", "experiment", parent)],
            records,
            feedback,
        )
        versions = {
            "base": reference()["base"],
            "hand": binding(env, env.root),
            "h1": binding(env, parent),
            **{tag: binding(env, d["chosen"]) for tag, d in second.items()},
        }
        same(versions, load(folder / "frozen_arms.json"), "frozen arms")
        events = _check_history(folder, env)
        selection_hash = fingerprint([first, second])
        locked = _check_lock(folder, versions, selection_hash, sealed=sealed)
        sealed_report = _sealed_replay(folder, versions, env) if sealed else None
    return {
        "verified": True,
        "rejected_archive_checked": bool(prior_events),
        "runlock_checked": locked,
        "sealed_review": sealed_report,
        "feedback": impl["feedback"],
        "rejected_events": prior_events,
        "formal_events": events,
        "scripted_runs": records.scripted,
        "unique_model_receipts": len(records.receipts),
        "model_runs_including_proposals": len(records.runs) - records.scripted,
        "proposals": records.proposals,
        "selection": {
            name: decision["reports"][decision["chosen"]]["groups"]["selection"]
            if decision["advanced"]
            else None
            for name, decision in {**first, **second}.items()
        },
        "arms": versions,
        "selection_hash": selection_hash,
        "arms_hash": fingerprint(versions),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--sealed", action="store_true")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(replay(args.folder, sealed=args.sealed)), indent=2))
