"""Use the original inherited runtime, without the common action table."""

import argparse
import asyncio
import re
from pathlib import Path

from app.harness.rsi.optimizer import pages, parse, propose
from app.harness.rsi.versions import fingerprint
from app.models.types import ModelResponse

from .rsi_batch import clock_check, code_hashes, freeze, load, save
from .rsi_blind_data import BLOCKS, H1, H1_ID, HAND, TAGS, rows_for, setup
from .rsi_replay import require, same
from .rsi_search import rejections
from .rsi_trial import MODEL, Instrument, bill, flash, provider, registry

BLOCK_ORDER = (*BLOCKS, "original")


class PromptAudit:
    """Inspect precisely what reaches the provider, including explicit re-reads."""

    def __init__(self, query, client=None, record=None):
        self.config = client.config if client else provider(False)
        self.expected = query
        self.client = client
        self.record = record
        self.replies = []
        self.instructions = []

    async def complete(self, request):
        user = [m.content for m in request.messages if m.role == "user"]
        require(user and user[-1] == self.expected, "Changed optimization instruction")
        excluded = ("可行动作表", "宿主按全部开发组", "有机会重新看见完整记录")
        for msg in request.messages:
            if msg.role in ("system", "user", "tool"):
                require(
                    not any(k in (msg.content or "") for k in excluded), "Table leak"
                )
        self.instructions.append(fingerprint(user[-1]))
        require(len(self.instructions) <= 3, "Too many proposer requests")
        if self.client:
            clock_check()
            response = await self.client.complete(request)
        else:
            index = len(self.replies)
            same(
                fingerprint(request.model_dump(mode="json")),
                self.record["receipts"][index]["hash"],
                "wire request",
            )
            response = ModelResponse.model_validate(self.record["replies"][index])
        self.replies.append(
            response.model_dump(
                mode="json", exclude={"raw": True, "message": {"reasoning"}}
            )
        )
        return response


def validate(raw, visible):
    try:
        return parse(raw, H1, set().union(*visible)).changes, None
    except ValueError as exc:
        return (), str(exc)[:300]


async def propose_once(folder, spec, block, tag, rows, client=None, stored=None):
    query = spec["protocol"]["instructions"]
    policy = HAND if tag == "f2" else H1
    transport = PromptAudit(query, client, stored)
    meter = Instrument(transport, proposal=True)
    models = registry(meter)
    try:
        row = await propose(
            models,
            provider="deepseek",
            model=MODEL,
            rows=rows,
            parent_id=H1_ID,
            target=H1,
            proposer=policy,
            prior=[HAND],
            rejected=rejections(folder.parent / "flash1214"),
        )
    finally:
        await models.close()
    visible = [
        sorted(set(re.findall(r"(?m)^OBS=([\w-]+)", "\n".join(v.values()))))
        for v in meter.views
    ]
    changes, invalid = validate(row["raw"], visible)
    offered = [c.apply(H1).model_dump() for c in changes]
    row.update(
        bill(meter),
        block=block,
        tag=tag,
        proposer_id=spec["prior"]["hand" if tag == "f2" else "h1"]["version_id"],
        visible=visible,
        offered=offered,
        rejected=invalid,
        replies=transport.replies,
        actual_prompts=transport.instructions,
    )
    require(row["source_hash"] == fingerprint(pages(rows, H1_ID)), "Incorrect evidence")
    require(row["prompt_hash"] == fingerprint(query), "Different proposer prompt")
    if block == "original":
        old = load(folder.parent / "flash1214" / "second" / (tag + ".json"))
        same(row["source_hash"], old["source_hash"], "paired historical input")
        require(row["prompt_hash"] != old["prompt_hash"], "Old prompt was not removed")
    if stored:
        for a, b in zip(row["receipts"], stored["receipts"], strict=True):
            for k in ("ts", "elapsed"):
                a[k] = b[k]
        row["run_id"] = stored["run_id"]
        same(row, stored, "reconstructed proposal")
    return row


def inputs(folder):
    spec = setup(folder)
    same(load(folder / "task_manifest.json"), spec, "execution manifest")
    blocks = {b: rows_for(folder, b) for b in BLOCK_ORDER}
    lock = {
        "task": fingerprint(spec),
        "sources": {k: fingerprint(pages(v, H1_ID)) for k, v in blocks.items()},
        "code": code_hashes([Path(__file__)]),
    }
    return spec, blocks, lock


def order():
    for i, block in enumerate(BLOCK_ORDER):
        for tag in TAGS if i % 2 == 0 else TAGS[::-1]:
            yield block, tag


async def run(folder, live):
    spec, blocks, lock = inputs(folder)
    if live:
        freeze(folder / "proposal_lock.json", lock)
    else:
        same(lock, load(folder / "proposal_lock.json"), "proposal lock")
    client = flash() if live else None
    sem = asyncio.Semaphore(6)

    async def one(b, t):
        path = folder / "proposals" / f"{b}-{t}.json"
        async with sem:
            if path.exists() or not live:
                record = load(path)
                return await propose_once(folder, spec, b, t, blocks[b], stored=record)
            row = await propose_once(folder, spec, b, t, blocks[b], client=client)
            save(path, row)
            return row

    try:
        records = await asyncio.gather(*(one(b, t) for b, t in order()))
    finally:
        if client:
            await client.close()
    for r in records:
        print(
            r["block"],
            r["tag"],
            list(map(len, r["visible"])),
            r["tools"],
            r["offered"],
            r["rejected"],
        )
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.folder, args.live))
