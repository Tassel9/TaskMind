"""Change only the last instruction on all previously clean two-action histories."""

import argparse
import asyncio
import gzip
import json
from collections import Counter
from pathlib import Path

import httpx

from app.harness.rsi.verification import finalize_request
from app.harness.rsi.verification.tool import selected_policies
from app.models.types import Message, ModelRequest, ToolCall

from .rsi_batch import freeze, load
from .rsi_blind_select import key
from .rsi_cases import digest
from .rsi_local import Local, payload
from .rsi_replay import require, same
from .rsi_terminal_replay import replay


def restore(msg):
    data = msg.copy()
    if "tool_calls" in data:
        data["tool_calls"] = [
            ToolCall(
                id=c["id"],
                name=c["function"]["name"],
                arguments=c["function"]["arguments"],
            )
            for c in data["tool_calls"]
        ]
    return Message(**data)


async def run(root, out, live):
    replay(root, out)
    dest = root / "qwen4"
    old = {r["run"]: r for r in load(out / "terminal.json")["decisions"]}
    histories = []
    for f in sorted((dest / "search").glob("run*.json")):
        row = load(f)
        if (
            row["stage"] == "B"
            and row["failure"] in (None, "invalid_terminal")
            and row["calls"] == 3
        ):
            require(row["tools"] == 2, "unbound history")
            histories.append(row)
    require(len(histories) == 84, "wrong population")
    freeze(out / "closing-plan.json", [r["receipts"][-1]["hash"] for r in histories])
    stats = Counter()
    logs = []
    async with httpx.AsyncClient(trust_env=False, timeout=180) as http:
        for r in histories:
            rid = r["run_id"]
            wire = json.loads(
                gzip.decompress(
                    (dest / "wire/search" / rid / "02.json.gz").read_bytes()
                )
            )["request"]
            req = ModelRequest(
                model=wire["model"],
                messages=tuple(restore(m) for m in wire["messages"]),
                max_output_tokens=wire["max_tokens"],
            )
            same(digest(payload(req, 0.2)), r["receipts"][-1]["hash"], "history")
            meter = Local(
                http if live else None, out / "wire/closing" / rid, proposal=True
            )
            response = await meter.complete(finalize_request(req))
            msg = response.message
            try:
                offered = selected_policies(
                    None if msg.tool_calls else msg.content, r["attempts"]
                )
            except (TypeError, ValueError, RecursionError):
                offered = None
            useful = any(r["audit"][key(v)]["full"]["useful"] for v in offered or [])
            stats["prior_valid"] += int(rid in old)
            stats["prior_useful"] += int(old.get(rid, {}).get("useful", False))
            stats["valid"] += int(offered is not None)
            stats["useful"] += int(useful)
            stats["empty"] += int(offered == [])
            logs.append(
                dict(run=rid, offered=offered, useful=useful, receipt=meter.calls[0])
            )
            if len(logs) % 12 == 0:
                print(len(logs), dict(stats), flush=True)
    freeze(out / "closing.json", dict(summary=stats, rows=logs))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("round4", type=Path)
    cli.add_argument("out", type=Path)
    cli.add_argument("--live-local", action="store_true")
    args = cli.parse_args()
    asyncio.run(run(args.round4, args.out, args.live_local))
