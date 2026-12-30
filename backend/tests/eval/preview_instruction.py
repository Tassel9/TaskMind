"""Independent sensitivity check for issue 12. No change to runtime defaults."""

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path

from app.harness.strategies import Strategy
from tests.eval.preview_boundaries import build, public, registry, score, trial


def pairs():
    for group in (0, 2):
        for k in range(4):
            c = build(group, k, start=95040)
            for ask in (k % 2, 1 - k % 2):
                prefix = (
                    "完整记录不可见时，请先调用 read_file 工具读取下面指定的文件。"
                    if ask
                    else ""
                )
                yield ask, dict(c, prompt=prefix + c["prompt"])


async def run(path):
    reg = registry()
    try:
        with path.open("x", encoding="utf8") as stream:
            for ask, case in pairs():
                row = await trial(reg, case, Strategy.BASELINE)
                print(json.dumps(dict(row, explicit=ask)), file=stream, flush=True)
                print(ask, case["case"], row["answer"], row["reads"], flush=True)
    finally:
        await reg.close()


def review(path):
    results = [Counter(), Counter()]
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for (ask, case), row in zip(pairs(), rows, strict=True):
        assert (row["case"], row["explicit"]) == (case["case"], ask)
        assert row["strategy"] == Strategy.BASELINE
        results[ask].update(score(row, case))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", type=Path)
    mode.add_argument("--live", type=Path)
    mode.add_argument("--review", type=Path)
    args = parser.parse_args()
    if args.plan:
        with args.plan.open("x", encoding="utf8") as fp:
            json.dump([public(c) for _, c in pairs()], fp, ensure_ascii=False, indent=2)
    elif args.live:
        asyncio.run(run(args.live))
    else:
        print(json.dumps(review(args.review), indent=2))
