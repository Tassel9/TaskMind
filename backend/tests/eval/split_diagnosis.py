"""Optional, separate follow-up to the frozen strict JSON experiment."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from pathlib import Path
from unittest.mock import patch

from app.models.config import ProviderConfig
from app.models.registry import ModelAdapterRegistry
from tests.eval import split_audit as audit

BASE_JUDGE = audit.diagnose
FENCE = re.compile(r"\x60{3}(?:json)?[ \t]*\r?\n(.*?)\r?\n\x60{3}", re.I | re.S)


class Diagnostic(audit.Local):
    async def complete(self, request):
        response = await super().complete(request)
        if not self.receipts[-1]["child"]:
            self.parent_text = response.message.content
        return response


def shape(text, expected):
    value = audit.decoded(text)
    obj = value if isinstance(value, dict) else {}
    return dict(
        object=isinstance(value, dict),
        extra_keys=len(set(obj) - set(expected)),
        missing_keys=len(set(expected) - set(obj)),
        pairs=[obj.get(k) == expected[k] for k in ("A", "B")],
        relation_present="关系" in obj,
        relation_correct=obj.get("关系") == expected["关系"],
        exact=value == expected,
    )


def diagnose(case, result, local, reader):
    row = BASE_JUDGE(case, result, local, reader)
    text = result.content or ""
    match = FENCE.fullmatch(text.strip())
    expected = case.data["answer"]
    # Never rewrite the scored result or treat arbitrary prose as an answer.
    return dict(
        **row,
        wire_same=local.parent_text == text,
        strict=shape(text, expected),
        fenced=bool(match),
        peeled=shape(match[1] if match else text, expected),
    )


def order():
    for repeat in (1, 2):
        for arm in audit.ARMS if repeat == 1 else audit.ARMS[::-1]:
            yield audit.ORIGINAL, arm, repeat


def plan(folder):
    return dict(
        description="Post-hoc old-case follow-up, independent of primary score",
        source=audit.sha(Path(__file__).read_text(encoding="utf8")),
        primary_plan=audit.sha((folder / "plan.json").read_text(encoding="utf8")),
        primary_receipts=audit.sha(
            (folder / "trials.jsonl").read_text(encoding="utf8")
        ),
        transformation="Strip a single complete JSON code fence for diagnosis only",
        schedule=[audit.meta(c, arm, repeat) for c, arm, repeat in order()],
    )


async def live(path):
    registry = ModelAdapterRegistry()
    config = ProviderConfig(
        provider=audit.PROVIDER,
        model=audit.MODEL,
        base_url=audit.URL,
        api_key="local-only",
        api_style="chat_completions",
        max_retries=0,
    )
    registry.register(audit.PROVIDER, Diagnostic, config=config)
    try:
        with (
            path.open("x", encoding="utf8") as f,
            patch.object(audit, "diagnose", diagnose),
        ):
            for c, arm, i in order():
                row = await audit.trial(registry, c, arm, i)
                f.write(
                    json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                )
                f.flush()
                audit.validate(row)
                print(
                    arm.value,
                    i,
                    row["calls"],
                    row["first"],
                    row["fenced"],
                    row["peeled"]["exact"],
                    flush=True,
                )
    finally:
        await registry.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["freeze", "live", "check"])
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    folder = args.folder
    manifest = folder / "followup.json"
    results = folder / "followup.jsonl"
    if json.loads((folder / "plan.json").read_bytes()) != audit.plan():
        raise ValueError("Primary plan changed")
    if args.mode == "freeze":
        with manifest.open("x", encoding="utf8") as f:
            json.dump(plan(folder), f, indent=2)
            f.write("\n")
        return
    if json.loads(manifest.read_bytes()) != plan(folder):
        raise ValueError("Follow-up plan changed")
    primary = [
        json.loads(r) for r in (folder / "trials.jsonl").read_bytes().splitlines()
    ]
    if sum(r["calls"] for r in primary) + 4 * audit.LIMIT > audit.CAP:
        raise ValueError("Insufficient request headroom")
    if args.mode == "live":
        asyncio.run(live(results))
    rows = [json.loads(line) for line in results.read_bytes().splitlines()]
    for row, expected in zip(rows, plan(folder)["schedule"], strict=True):
        audit.validate(row)
        assert all(row[key] == value for key, value in expected.items())
        assert row["flags"]["parse"] == row["strict"]["object"]
        assert row["fenced"] or row["strict"] == row["peeled"]
    ids = [r["id_hash"] for run in primary + rows for r in run["receipts"]]
    assert len(ids) == len(set(ids)) <= audit.CAP
    print("Verified", len(rows), "follow-up runs and", len(ids), "total requests")


if __name__ == "__main__":
    main()
