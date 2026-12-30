"""Offline check of the current backend against saved local Qwen4 exchanges.

Run from backend with python -B -m tests.eval.habit_v5_replay --source DIR
--out FILE. Abort reuse of any reply whose full model request digest changed.
Only classifier and main requests are replayed. The probes have a private
ordinary memory per session. The trace omitted tool arguments and reflection
replies. Tool histories need fresh local runs. Test reflection separately.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from app.agent.memory_post_run import PostRunMemoryCoordinator
from app.memory.preferences.diagnostics import capture
from app.models.adapter import ModelAdapter
from app.models.config import ProviderConfig
from app.models.types import Message, MessageRole, ModelResponse, ModelUsage
from tests.eval import daily_preferences as daily
from tests.eval import habit_v5_local as pilot


class Playback(ModelAdapter):
    def __init__(self, rows):
        super().__init__(
            ProviderConfig(
                provider="qwen",
                model=pilot.MODEL,
                api_key="offline",
                base_url=pilot.URL,
                api_style="chat_completions",
                max_retries=0,
            )
        )
        self.tape = []
        self.matched = 0
        self.problem = ""
        for r in rows:
            if r["tools"] or not r["ok"]:
                raise ValueError("Only direct successful chat is supported")
            for c in r["calls"]:
                if c.get("model") != pilot.MODEL:
                    raise ValueError("Unexpected model")
                self.tape.append((c, r["phase"], c.get("proposal", r["text"])))
                if not c["analysis"]:
                    break
            else:
                raise ValueError("Main call missing")

    async def complete(self, request):
        digest = hashlib.sha256(
            request.model_dump_json(exclude_none=True).encode()
        ).hexdigest()
        if not self.problem:
            if self.matched >= len(self.tape):
                self.problem = "extra request"
            else:
                c, phase, text = self.tape[self.matched]
                if digest != c["request_sha256"]:
                    self.problem = f"changed request {self.matched + 1} ({phase})"
        if self.problem:
            raise ValueError(self.problem)
        self.matched += 1
        return ModelResponse(
            id=f"test-{self.matched}",
            provider="qwen",
            model=pilot.MODEL,
            message=Message(role=MessageRole.ASSISTANT, content=text),
            usage=ModelUsage(
                input_tokens=c["input"],
                output_tokens=c["output"],
                cached_input_tokens=c["cached"],
            ),
        )

    async def close(self):
        pass


def normalized(record):
    def items(snapshot):
        return [
            {k: v for k, v in i.items() if k not in ("id", "updated_at")}
            for i in snapshot
        ]

    result = []
    ids = {}
    for r in record["rows"]:
        d = r["decision"]
        rel = r.get("relation", {})
        ids[r["run_id"]] = len(ids) + 1
        result.append(
            (
                r["phase"],
                r["prompt"],
                r["text"],
                r["ok"],
                r["tools"],
                r["persisted_hint"],
                r["hint"],
                bool(r["result_id"]),
                d.get("status"),
                d.get("event"),
                [i["value"] for i in r["items"] if i["id"] in d.get("used", [])],
                items(r["items"]),
                ids.get(rel.get("parent")),
                rel.get("independent"),
                rel.get("origin"),
            )
        )
    return items(record["frozen"]["items"]), result


async def replay(record):
    if any(row["tools"] or not row["ok"] for row in record["rows"]):
        return dict(
            key=record["case"]["key"],
            expected=0,
            matched=0,
            error="live recheck needed: tool or failed turn",
        )
    transport = Playback(record["rows"])
    try:
        actual = await pilot.run_case(
            daily, capture, transport, record["case"], record["v5"]
        )
        if transport.matched != len(transport.tape):
            transport.problem = transport.problem or "missing request"
        elif normalized(record) != normalized(actual):
            transport.problem = "state, lineage or output changed"
    except Exception as exc:
        if not transport.problem:
            raise
        if isinstance(exc, OSError):
            raise
    return dict(
        key=record["case"]["key"],
        expected=len(transport.tape),
        matched=transport.matched,
        error=transport.problem,
    )


async def main(args):
    manifest = json.loads((args.source / "manifest.json").read_text("utf8"))
    if manifest["url"] != pilot.URL or manifest["model"] != pilot.MODEL:
        raise ValueError("Expected local Qwen4 manifest")
    plans = [pilot.plan(*s) for s in pilot.cases()]
    if plans != manifest["cases"]:
        raise ValueError("Different test protocol")
    daily.MODEL, daily.ENDPOINT = pilot.MODEL, pilot.URL
    results = []

    async def skip(*args, **kwargs):
        pass

    with patch.object(PostRunMemoryCoordinator, "schedule", skip):
        for spec in plans:
            if args.key and args.key != spec["key"]:
                continue
            record = json.loads(
                (args.source / (spec["key"] + ".json")).read_text("utf8")
            )
            if record["case"] != spec or record["v5"] != manifest["v5"]:
                raise ValueError("Different case")
            result = await replay(record)
            print(result, flush=True)
            results.append(result)
    if not results:
        raise ValueError("No matching history")
    report = dict(
        v5=manifest["v5"],
        cases=results,
        verified=sum(not r["error"] for r in results),
        expected=sum(r["expected"] for r in results),
        matched=sum(r["matched"] for r in results),
    )
    args.out.write_text(json.dumps(report, indent=2), encoding="utf8")
    return 0 if report["verified"] == len(results) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--key")
    raise SystemExit(asyncio.run(main(parser.parse_args())))
