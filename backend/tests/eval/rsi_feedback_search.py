"""Compare standard, receipt-only and per-example feedback on identical H1 data."""

import argparse
import asyncio
import json
import time
from contextvars import Context
from pathlib import Path

from app.harness.rsi.verification import instruction, propose_verified
from app.harness.rsi.verification.tool import ReplayResult
from app.harness.rsi.versions import fingerprint
from app.models.adapter import ModelAdapter
from app.models.types import ModelResponse

from .rsi_batch import ROOT, clock_check, code_hashes, freeze, load, save
from .rsi_blind_data import BLOCKS, H1, H1_ID, HAND, TAGS, dev_tasks
from .rsi_blind_proposals import inputs, propose_once
from .rsi_replay import _check_delivery, require, same
from .rsi_search import FLAGS, rejections
from .rsi_trial import MODEL, flash, price, provider, trial

MODES = ("ordinary", "receipt", "feedback")
SAMPLES = 3
SOURCE = ROOT / "app/harness/rsi/verification"


def protocol(folder):
    previous = folder.parent / "no-table"
    spec, blocks, old = inputs(previous)
    same(old, load(previous / "proposal_lock.json"), "historical H1 context")
    rejected = rejections(folder.parent / "flash1214")
    query = instruction(H1, [HAND], rejected)
    config = dict(
        base_proposals=fingerprint(old),
        prior=spec["prior"],
        model=MODEL,
        instructions=query,
        ordinary=spec["protocol"]["instructions"],
        sources=code_hashes([Path(__file__), *SOURCE.glob("*.py")]),
        budget=dict(
            model_calls=3, tool_calls=2, output_per_request=1800, temperature=0.2
        ),
        replay="scripted native runtime restricted to cited development cases",
        blocks=BLOCKS,
        repeats=SAMPLES,
        modes=MODES,
        tags=TAGS,
        common_start="receipt/feedback share provider response 1",
    )
    return spec, blocks, rejected, config


def stable_request(request):
    # Remove wall-time variation from the control. All tool payloads stay intact.
    messages = []
    for m in request.messages:
        if m.role == "tool":
            contents = json.loads(m.content)
            contents["duration_ms"] = 0.0
            m = m.model_copy(
                update={
                    "content": json.dumps(
                        contents, ensure_ascii=False, separators=(",", ":")
                    )
                }
            )
        messages.append(m)
    return request.model_copy(
        update={
            "messages": tuple(messages),
            "temperature": 0.2,
            "extra_body": {"thinking": {"type": "disabled"}},
        }
    )


class Tape(ModelAdapter):
    def __init__(self, client, seed, expected):
        super().__init__(client.config if client else provider(False))
        self.client = client
        self.seed = seed
        self.expected = expected
        self.entries = []

    async def close(self):
        pass

    async def complete(self, request):
        req = stable_request(request)
        pos = len(self.entries)
        require(pos < 3 and req.model == MODEL, "proposal budget")
        require(
            all(t.name in ("read_file", "verify_candidate") for t in req.tools),
            "unexpected proposal capability",
        )
        users = [m.content for m in req.messages if m.role == "user"]
        require(
            users[-1] == self.expected
            and all("可行动作表" not in (m.content or "") for m in req.messages),
            "unexpected table or instruction",
        )
        h = fingerprint(req.model_dump(mode="json"))
        results = [
            json.loads(m.content).get("output")
            for m in req.messages
            if m.role == "tool" and m.name == "verify_candidate"
        ]
        if pos < len(self.seed):
            saved = self.seed[pos]
            same(h, saved["hash"], "shared/replayed provider request")
            ts = saved["ts"]
            response = ModelResponse.model_validate(saved["response"])
        else:
            require(self.client is not None, "unexpected extra call during replay")
            clock_check()
            ts = time.time()
            response = await self.client.complete(req)
        u = response.usage
        require(
            response.model == MODEL
            and response.provider == "deepseek"
            and response.id
            and u.model_calls == 1
            and u.output_tokens <= 1800
            and u.cached_input_tokens is not None
            and u.uncached_input_tokens is not None
            and u.cached_input_tokens + u.uncached_input_tokens == u.input_tokens
            and u.total_tokens == u.input_tokens + u.output_tokens,
            "receipt drift",
        )
        self.entries.append(
            dict(
                hash=h,
                ts=ts,
                returned=results,
                response=response.model_dump(
                    mode="json", exclude={"raw": True, "message": {"reasoning"}}
                ),
            )
        )
        return response


class BoundReplay:
    def __init__(self, folder, blocks, live):
        self.folder = folder / "checks"
        self.cases = {c.case_id: c for b in BLOCKS for c in dev_tasks(b)}
        self.rows = {r.group: r for b in BLOCKS for r in blocks[b]}
        self.live = live
        self.locks = {}
        self.checked = set()

    async def __call__(self, row, policy):
        require(
            self.rows.get(row.group) == row and row.parent == H1_ID, "not an H1 case"
        )
        c = self.cases[row.group]
        require(
            c.split == "dev" and not row.visible and row.rereads > 0,
            "not a development failure",
        )
        name = f"{row.group}-{policy.max_matches}-{policy.context_lines}.json"
        path = self.folder / name
        async with self.locks.setdefault(name, asyncio.Lock()):
            if not path.exists() and self.live:
                # This is a separate host fixture replay with its own sandbox,
                # script-only model, evidence DB and budget. Never inherit a
                # proposer's nested-agent settings or transport.
                r = await asyncio.create_task(trial(c, policy), context=Context())
                r.update(root=row.root, parent=row.parent)
                save(path, r)
            r = load(path)
            same(
                [r["root"], r["parent"], r["case_id"], r["spec_hash"], r["policy"]],
                [row.root, row.parent, c.case_id, c.spec_hash, policy.model_dump()],
                "counterexample binding",
            )
            require(r["cost"] is None and r["split"] == "dev", "untrusted verification")
            _check_delivery(r, c, name)
            self.checked.add(name)
            return ReplayResult(
                group=c.case_id,
                parent=row.parent,
                root=row.root,
                policy=policy,
                visible=r["visible"],
                direct=r["no_reread_correct"],
                correct=r["correct"],
                blocked=any(r[f] for f in FLAGS),
            )


def identifiers():
    for rep in range(1, SAMPLES + 1):
        for i, b in enumerate(BLOCKS):
            for tag in TAGS if (i + rep) % 2 else TAGS[::-1]:
                yield b, rep, tag


def charges(records):
    # Prefix requests shared between the two branches are billed only once.
    calls = {}
    for r in records:
        if r["mode"] == "ordinary":
            items = [(c["id"], c["hit"], c["miss"], c["out"]) for c in r["receipts"]]
        else:
            items = []
            for e in r["tape"]:
                resp = e["response"]
                u = resp["usage"]
                items.append(
                    (
                        resp["id"],
                        u["cached_input_tokens"],
                        u["uncached_input_tokens"],
                        u["output_tokens"],
                    )
                )
        for i, (uid, h, m, o) in enumerate(items):
            if i == 0 and r.get("shared_first"):
                require(
                    uid in calls and calls[uid] == (h, m, o), "missing common prefix"
                )
            else:
                require(uid and uid not in calls, "duplicate charge")
                calls[uid] = (h, m, o)
    return calls


async def search(folder, live, workers=8):
    previous = folder.parent / "no-table"
    spec, blocks, rejected, config = protocol(folder)
    check = BoundReplay(folder, blocks, live)

    def verify(name, obj):
        if live:
            freeze(folder / name, obj)
        else:
            same(load(folder / name), obj, name)

    verify("protocol.json", config)
    client = flash() if live else None
    limit = asyncio.Semaphore(workers)

    async def one(block, rep, tag):
        key = f"{block}-{rep}-{tag}"
        async with limit:
            rows = blocks[block]
            outputs = []
            first = None
            modes = (
                ("receipt", "feedback")
                if (int(block[-1]) + rep + int(tag == "r2")) % 2
                else ("feedback", "receipt")
            )
            for mode in ("ordinary", *modes):
                path = folder / "proposals" / f"{key}-{mode}.json"
                prior = load(path) if path.exists() or not live else None
                if mode == "ordinary":
                    saved = (
                        {k: v for k, v in prior.items() if k not in {"mode", "rep"}}
                        if prior
                        else None
                    )
                    r = await propose_once(
                        previous,
                        spec,
                        block,
                        tag,
                        rows,
                        client if prior is None else None,
                        stored=saved,
                    )
                else:
                    seed = prior["tape"] if prior else ([first] if first else [])
                    adapter = Tape(
                        client if prior is None else None, seed, config["instructions"]
                    )
                    r = await propose_verified(
                        adapter,
                        provider="deepseek",
                        model=MODEL,
                        rows=rows,
                        parent_id=H1_ID,
                        target=H1,
                        proposer=HAND if tag == "f2" else H1,
                        prior=[HAND],
                        replay=check,
                        rejected=rejected,
                        feedback=mode == "feedback",
                    )
                    require(adapter.entries, "empty proposal run")
                    if first:
                        same(adapter.entries[0], first, "different first action")
                    r.update(
                        tape=adapter.entries,
                        shared_first=first is not None,
                        tag=tag,
                        block=block,
                        calls=len(adapter.entries),
                        proposer_id=spec["prior"]["hand" if tag == "f2" else "h1"][
                            "version_id"
                        ],
                    )
                    first = adapter.entries[0]
                r.update(mode=mode, rep=rep)
                if prior is not None:
                    r["run_id"] = prior["run_id"]
                    same(r, prior, "proposal replay")
                else:
                    save(path, r)
                outputs.append(r)
            require(len({r["source_hash"] for r in outputs}) == 1, "unequal evidence")
            same(
                outputs[1]["visible"][0], outputs[2]["visible"][0], "unbalanced context"
            )
            initial = first["response"]["message"]["tool_calls"]
            if initial and initial[0]["name"] == "verify_candidate":
                same(
                    outputs[1]["attempts"][:1],
                    outputs[2]["attempts"][:1],
                    "changed first check",
                )
            return outputs

    try:
        groups = await asyncio.gather(*(one(*k) for k in identifiers()))
    finally:
        if client:
            await client.close()
    records = [r for group in groups for r in group]
    require(len(set(r["run_id"] for r in records)) == len(records), "duplicate run")
    require(
        len(list((folder / "proposals").glob("*.json"))) == len(records),
        "extra proposal",
    )
    require(
        {p.name for p in check.folder.glob("*.json")} == check.checked, "extra check"
    )
    calls = charges(records)
    amounts = list(map(sum, zip(*calls.values(), strict=True)))
    summary = dict(
        attempts=len(records),
        calls=len(calls),
        cost=price(*amounts),
        checks=len(check.checked),
        records=fingerprint(records),
        verification=fingerprint(
            {p.name: load(p) for p in sorted(check.folder.glob("*.json"))}
        ),
    )
    verify("search.json", summary)
    print(summary, flush=True)
    return records


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    cli.add_argument("--live", action="store_true")
    cli.add_argument("--workers", type=int, default=8)
    args = cli.parse_args()
    asyncio.run(search(args.folder, args.live, args.workers))
