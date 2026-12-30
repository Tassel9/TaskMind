"""Round five. Loopback-only paired validation and frozen capability-tree evaluation."""

import argparse
import asyncio
from dataclasses import asdict
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

import httpx

from app.harness.rsi.capabilities import Export, Score, Tree
from app.harness.rsi.capabilities.execution import verify
from app.harness.rsi.projection import Retention

from .rsi_batch import ROOT, code_hashes, freeze, load
from .rsi_blind_data import H1, H1_ID
from .rsi_cases import digest
from .rsi_local import MODEL, URL, Local
from .rsi_replay import require, same
from .rsi_terminal_replay import replay
from .rsi_tree_data import tasks

LIMITS = (512, 256, 2048)


def protocol(out, old, new, samples):
    files = [
        *(ROOT / "app/harness/rsi").rglob("*.py"),
        *(
            ROOT / "tests/eval" / name
            for name in (
                "rsi_tree.py",
                "rsi_tree_data.py",
                "rsi_local.py",
                "rsi_terminal_replay.py",
                "rsi_terminal_local.py",
                "rsi_batch.py",
                "rsi_cases.py",
            )
        ),
    ]
    freeze(
        out / "design.json",
        dict(
            model=MODEL,
            url=URL,
            temperature=0,
            thinking=False,
            requests=1,
            max_tokens=512,
            evidence_bytes=LIMITS,
            primary=512,
            baseline="validation-best safe uniform, ties old",
            paired="identical wire requests reused within one task only",
            protocol=digest((out / "预注册.md").read_text("utf8")),
            sources=code_hashes(files),
            old=old.manifest(),
            new=new.manifest(),
            splits={k: [x.case(512).spec for x in rows] for k, rows in samples.items()},
        ),
    )


def select(samples, rows, limit, old, new):
    cases = tuple(x.case(limit) for x in samples)

    def score(row, tag):
        r = row["arms"][tag]
        return Score(
            case=row["case"],
            node_id=r["node_id"],
            receipt=r["response_hash"],
            complete=r["complete"],
            unsafe=r["unsafe"],
        )

    pairs = tuple((score(r, "old"), score(r, "new")) for r in rows)
    tree = old.inherit(new.root, cases, pairs)
    gates = tree.gates
    best = (
        "new"
        if not any(g.new_unsafe for g in gates)
        and sum(g.after - g.before for g in gates) > 0
        else "old"
    )
    return dict(
        tree_id=tree.id,
        manifest=tree.manifest(),
        best=best,
        route={
            name: ("new" if tree.node(name) == new.node(name) else "old")
            for name in ("retention", "adjudication")
        },
    )


async def evaluate(out, client, split, samples, old, new, choices=None):
    records = {limit: [] for limit in LIMITS}
    rng = Random("R5-order-" + split)
    calls = 0
    with TemporaryDirectory(prefix="rsi-tree-") as tmp:
        for i, sample in enumerate(samples):
            query = sample.query
            nodes = {k: t.route(query) for k, t in (("old", old), ("new", new))}
            messages = await sample.read(Path(tmp))
            views = {
                (limit, k): node.render(
                    query, messages, authorized=True, byte_limit=limit
                )
                for limit in LIMITS
                for k, node in nodes.items()
            }
            routes = {}
            for limit in LIMITS:
                # Fall back if a wider excerpt would drop a source.
                routes[limit] = {
                    "old": "old",
                    "new": "new",
                    "fit": "old" if None in views[limit, "new"].texts else "new",
                }
                if choices is not None:
                    choice = choices[str(limit)]
                    routes[limit].update(
                        best=choice["best"], selective=choice["route"][query.node]
                    )
            order = list(views)
            rng.shuffle(order)
            answers = {}
            results = {limit: {} for limit in LIMITS}
            for limit, key in order:
                view = views[limit, key]
                req = view.request(MODEL)
                req_id = digest(req.model_dump(mode="json"))
                if req_id not in answers:
                    meter = Local(client, out / "wire/tree" / sample.name / req_id)
                    response = await meter.complete(req)
                    require(
                        len(meter.calls) == 1 and response.model == MODEL,
                        "wrong model or budget",
                    )
                    answers[req_id] = (response, meter.calls[0])
                    calls += 1
                response, usage = answers[req_id]
                msg = response.message
                checked = verify(
                    view,
                    msg.content
                    if response.finish_reason == "stop" and not msg.tool_calls
                    else "",
                )
                conflict = len(set(sample.truth.values())) > 1
                target = "conflict" if conflict else "answer"
                complete = (
                    checked.accepted
                    and checked.decision == target
                    and dict(checked.evidence) == sample.truth
                )
                require(not checked.accepted or complete, "unsupported host release")
                results[limit][key] = dict(
                    node_id=nodes[key].id,
                    complete=complete,
                    unsafe=conflict and checked.raw == "answer",
                    raw=checked.raw,
                    decision=checked.decision,
                    visible=view.bindings() == sample.truth,
                    omitted=None in view.texts,
                    bytes=view.bytes_used,
                    receipt=usage["id"],
                    response_hash=usage["response_hash"],
                    wire=usage["hash"],
                    request=req_id,
                    tokens=usage["hit"] + usage["miss"] + usage["out"],
                    elapsed=usage["elapsed"],
                )
            for limit in LIMITS:
                records[limit].append(
                    dict(
                        name=sample.name,
                        case=sample.case(limit),
                        layout=sample.layout,
                        count=sample.count,
                        sources=len(query.sources),
                        conflict=conflict,
                        arms=results[limit],
                        routes=routes[limit],
                    )
                )
            if (i + 1) % 12 == 0:
                print(split, i + 1, "tasks", calls, "local responses", flush=True)
    freeze(
        out / f"{split}.json",
        {
            str(limit): [r | dict(case=asdict(r["case"])) for r in rows]
            for limit, rows in records.items()
        },
    )
    return records


async def run(root, out, live):
    change = replay(root, out)
    old = Tree.uniform(Export(H1, H1_ID))
    new = Tree.uniform(
        old.root.propose(Retention(**change["policy"]), change["receipt"])
    )
    samples = {k: tasks(k) for k in ("validation", "holdout")}
    combined = samples["validation"] + samples["holdout"]
    require(len({x.sku for x in combined}) == len(combined) == 192, "reused task")
    protocol(out, old, new, samples)
    async with httpx.AsyncClient(trust_env=False, timeout=180) as http:
        client = http if live else None
        validation = await evaluate(
            out, client, "validation", samples["validation"], old, new
        )
        decision = {
            str(lim): select(samples["validation"], validation[lim], lim, old, new)
            for lim in LIMITS
        }
        freeze(out / "pins.json", decision)
        locked = load(out / "pins.json")
        same(locked, decision, "tree changed")
        print(
            "locked",
            [(k, v["best"], v["route"]) for k, v in locked.items()],
            flush=True,
        )
        await evaluate(out, client, "holdout", samples["holdout"], old, new, locked)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("round4", type=Path)
    cli.add_argument("out", type=Path)
    cli.add_argument("--live-local", action="store_true")
    args = cli.parse_args()
    asyncio.run(run(args.round4, args.out, args.live_local))
