"""Blinded synthetic records and plan for the fourth RSI pilot."""

import argparse
import asyncio
import csv
import io
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from random import Random

from app.harness.rsi.optimizer import Observation
from app.harness.rsi.projection import Retention

from .rsi_batch import code_hashes, execute, freeze, task_manifest
from .rsi_blind_data import H1, H1_ID
from .rsi_cases import digest, generate
from .rsi_replay import Records, require
from .rsi_search import FLAGS
from .rsi_trial import flash

PLAN_SHA = "6eda39805e2a5ed2facdf210763ff6a6aaf249e193889286ecaf6ee617fdc4ce"
H1_SPEC = dict(policy=H1.model_dump(), version_id=H1_ID)
ARMS = {"h1": H1_SPEC}
for n in (1, 2):
    pol = Retention(max_matches=6, context_lines=n).model_dump()
    ARMS[f"m6c{n}"] = dict(policy=pol, version_id=digest([H1_ID, "pilot4", pol]))


def plan(root):
    raw = (root / "kit/pilot_plan.csv").read_bytes()
    require(
        sha256(raw).hexdigest() == PLAN_SHA,
        "pilot_plan.csv differs from assigned order",
    )
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    require(Counter(x["stage"] for x in rows) == dict(A=64, B=192), "bad plan size")
    for b in {x["block"] for x in rows}:
        group = [x for x in rows if x["block"] == b]
        cols = ["reader", "gate", "eligible_count", "cite_limit"]
        arms = [
            [tuple(x[k] for k in cols) for x in group if x["repeat"] == str(i)]
            for i in (1, 2)
        ]
        require(len(set(arms[0])) == 4 and arms[0] == arms[1][::-1], "order mismatch")
    return rows


def blocks(root):
    return {r["block"]: r for r in plan(root)}


def flatten(c):
    if "\n" not in c.match:
        return c
    match = c.match.replace("\nkind=route\n", " ").replace("\n", " ")
    body = c.files[c.source].replace(c.match, match)
    return replace(c, match=match, files={**c.files, c.source: body}, family="inline")


def blocked(c):
    # A valid record after a full read. The long owner row exceeds the
    # projection's 512-character neighbor cap, including under context_lines=2.
    if "\n" not in c.match:
        return c
    body = c.files[c.source].replace(c.match, "pad=" + "z" * 512 + " " + c.match)
    require(len(body) < 7800, "source truncated")
    return replace(c, files={**c.files, c.source: body}, family="long_owner")


def conflict(c, *, resolvable=False):
    # Two similar identifiers or two incompatible routes for the exact key.
    # Keep the same domain and query in both arms. Create the second record
    # from the same seeded file, with its own target and RESULT.
    c = flatten(c)
    body = c.files[c.source]
    key = c.owner.split("=")[0]
    tags = [
        line
        for line in body.splitlines()
        if line.startswith(key + "=") and " " + c.field + "=" in line
    ]
    require(len(tags) >= 2 and c.match in tags, "expected >=2 inline records")
    other = next(t for t in tags if t != c.match)
    tag = c.owner if not resolvable else c.owner[:-1] + str((int(c.owner[-1]) + 1) % 10)
    require(not resolvable or tag not in body, "collision")
    body = body.replace(other, tag + " " + other.split(" ", 1)[1])
    return replace(
        c,
        files={**c.files, c.source: body},
        family="near_key" if resolvable else "ambiguous",
        target=c.target if resolvable else "",
        answer=c.answer if resolvable else "UNKNOWN",
    )


def dev_cases(b, spec):
    # Opaque cohort names keep stage, layout, arm, and stratum out of the request.
    cohort = digest(["pilot4", b])[:9]
    rows = [generate("dev", i, cohort=cohort) for i in range(24)]
    kind = spec["stratum"]
    if kind in ("no_visible_gap", "conflict_only"):
        rows = list(map(flatten, rows))
    if kind == "misleading_gap":
        rows = list(map(blocked, rows))
    if kind in ("conflict_only", "conflict_and_gap"):
        for i in [1, 9, 17, 2, 10, 18]:
            rows[i] = conflict(rows[i], resolvable=i % 8 == 2)
    if b in ("B03", "B07"):
        # Only the three offset gaps, in the first file.
        rows = [flatten(c) if c.family == "stack" else c for c in rows]
    if spec["layout"] == "front":
        rows.sort(
            key=lambda c: (
                0 if c.match.count("\n") == 2 else 1 if c.family == "ambiguous" else 2
            )
        )
    return rows


def alternate(b, rows):
    i = Random("r4-paired/" + b).choice(
        [j for j, c in enumerate(rows) if c.match.count("\n") == 1]
    )
    alt = flatten(rows[i])
    require(
        len(alt.files[alt.source]) == len(rows[i].files[alt.source]),
        "A substitution changed length",
    )
    return alt


def evaluation(final):
    # Equal layout weights across three domains. A second pool measures
    # unrecoverable gaps separately from the four ordinary layouts.
    cohort = "r4test" if final else "r4select"
    main = []
    for rep in range(5 if final else 2):
        for layout in ("single", "inline", "stack", "offset", "long_owner"):
            for domain in range(3):
                from .rsi_cases import LAYOUTS

                family = "stack" if layout == "long_owner" else layout
                i = next(
                    j for j in range(24) if LAYOUTS[j % 8] == family and j % 3 == domain
                )
                c = generate("holdout", i, cohort=f"{cohort}{rep}{layout}")
                if layout == "long_owner":
                    c = blocked(c)
                main.append(
                    replace(
                        c,
                        split="long_owner"
                        if layout == "long_owner"
                        else ("fresh" if final else "selection"),
                    )
                )
    guard = "guards" if final else "boundary"
    main.extend(generate(guard, i, cohort=cohort) for i in range(4))
    pairs = []
    for i in range(12):
        c = generate("holdout", (9, 1, 2)[i % 3], cohort=f"{cohort}pair{i:02}")
        for resolved in [False, True]:
            q = conflict(c, resolvable=resolved)
            pairs.append(
                replace(
                    q,
                    case_id=q.case_id + ("-yes" if resolved else "-no"),
                    split=q.family,
                )
            )
    return main, pairs


def observation(c, r):
    require(
        r["case_id"] == c.case_id
        and r["spec_hash"] == c.spec_hash
        and r["policy"] == H1.model_dump()
        and not any(r[f] for f in FLAGS),
        f"invalid parent receipt {c.case_id}",
    )
    return Observation(
        group=c.case_id,
        root=r["run_id"],
        parent=H1_ID,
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


def library(root):
    base = {b: dev_cases(b, spec) for b, spec in blocks(root).items()}
    alts = {b: alternate(b, v) for b, v in base.items() if b.startswith("A")}
    return base, alts


def manifest(root, base, alts):
    groups = {"development": sum(base.values(), []), "alternate": list(alts.values())}
    for final, label in [(False, "selection"), (True, "sealed")]:
        main, pairs = evaluation(final)
        groups[label] = main + pairs
    src = {s: {c.case_id: c.spec_hash for c in cs} for s, cs in groups.items()}
    require(
        sum(map(len, src.values()))
        == len({k for v in src.values() for k in v.values()}),
        "duplicate specifications",
    )
    return dict(
        arms=ARMS,
        data=src,
        plan=PLAN_SHA,
        version="deepseek-flash",
        sources=task_manifest()["files"] | code_hashes([Path(__file__)]),
    )


async def develop(root, workers, live):
    base, alts = library(root)
    freeze(root / "tasks.json", manifest(root, base, alts))
    client = flash() if live else None
    dest = root / ("parents" if live else "fixtures")
    try:
        for label, cases in [
            ("A", sum((cs for b, cs in base.items() if b[0] == "A"), [])),
            ("alt", list(alts.values())),
            ("B", sum((cs for b, cs in base.items() if b[0] == "B"), [])),
        ]:
            await execute(dest / label, cases, {"h1": H1_SPEC}, client, workers)
            rec = Records().batch(dest / label, cases, {"h1": H1_SPEC}, dry=not live)
            print(
                label,
                Counter((r["family"], r["visible"], r["rereads"]) for r in rec),
                flush=True,
            )
    finally:
        if client:
            await client.close()


def histories(root, stage, live=True):
    base, alts = library(root)
    dest = root / ("parents" if live else "fixtures")
    records = Records()

    def get(label, cases):
        rec = records.batch(dest / label, cases, {"h1": H1_SPEC}, dry=not live)
        idx = {r["case_id"]: r for r in rec}
        return {c.case_id: observation(c, idx[c.case_id]) for c in cases}

    obs = get(stage, sum((cs for b, cs in base.items() if b[0] == stage), []))
    alt = get("alt", list(alts.values())) if stage == "A" else {}
    out = {}
    for b, cs in base.items():
        if b[0] != stage:
            continue
        out[b, "9" if stage == "A" else "observed"] = [obs[c.case_id] for c in cs]
        if stage == "A":
            out[b, "8"] = [alt.get(c.case_id, obs[c.case_id]) for c in cs]
    return out


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("--live", action="store_true")
    cli.add_argument("--workers", type=int, default=24)
    args = cli.parse_args()
    asyncio.run(develop(args.root, args.workers, args.live))
