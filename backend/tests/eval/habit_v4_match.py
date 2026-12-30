"""Isolate matching from the acquisition of evidence, on frozen v3 examples.

Only labels are varied. No historic value is available to the scope model.
The reference labels are for offline diagnosis, never for learning or deployment.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from app.memory.preferences import policy
from app.memory.preferences.diagnostics import capture
from app.model_settings import load_effective_model_configuration
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle
from tests.eval.daily_preferences import ENDPOINT, MODEL, Audit
from tests.eval.habit_effect import write

# Defined from the training requests and neutral alternatives alone.
REFERENCE = {
    "book": ("个人读后感书名标注", "书名标点"),
    "route": ("个人徒步路线示意", "站点之间的连接符"),
    "workout": ("个人健身记录", "时长单位"),
    "memoir": ("个人童年回忆录", "叙述人称"),
    "heading": ("个人旅行相册英文标题", "大小写格式"),
}


def probes(root):
    for key, labels in REFERENCE.items():
        # Two opposite histories with identical classifier requests do not
        # constitute independent problems. Use one actual snapshot per family.
        group = json.loads((root / f"{key}-b.json").read_text("utf8"))
        (item,) = group["frozen"]["items"]
        assert item["state"] == "active"
        for phase in ("target", "near"):
            row = next(
                r
                for r in group["rows"]
                if r["phase"] == phase and r["strategy"] == "auto"
            )
            for reference in (False, True):
                scope, field = labels if reference else (item["scope"], item["field"])
                for attributes in (False, True):
                    for index in range(5):
                        yield dict(
                            case=key,
                            phase=phase,
                            reference=reference,
                            attributes=attributes,
                            index=index,
                            text=row["prompt"],
                            scope=scope,
                            field=field,
                        )


async def main(args):
    settings = load_effective_model_configuration().settings.model_copy(
        update={"model_max_retries": 0}
    )
    config = settings.provider_config("qwen")
    if (
        config.model != MODEL
        or config.api_style != ApiStyle.CHAT_COMPLETIONS
        or (config.base_url or "").rstrip("/") != ENDPOINT
    ):
        raise ValueError("Use the pinned official model")
    root = args.out
    root.mkdir(parents=True, exist_ok=False)
    tasks = list(probes(args.source))
    write(
        root / "manifest.json",
        {
            "tasks": tasks,
            "model": MODEL,
            "policy_sha256": hashlib.sha256(
                Path(policy.__file__).read_bytes()
            ).hexdigest(),
        },
    )
    models = ModelAdapterRegistry(settings)
    limit = asyncio.Semaphore(7)

    async def one(n, task):
        async with limit:
            model = Audit(models.get("qwen"))
            item = {"scope": task["scope"], "field": task["field"], "value": "X"}

            class Single:
                def get(self, provider):
                    return model

            with capture() as events:
                try:
                    p = await policy.predict(
                        Single(),
                        "qwen",
                        MODEL,
                        task["text"],
                        [item],
                        attributes=task["attributes"],
                    )
                    match = bool(p.matches)
                    error = None
                except Exception as exc:
                    match = False
                    error = type(exc).__name__
            record = {
                **task,
                "match": match,
                "error": error,
                "calls": model.calls,
                "events": events,
            }
            write(root / f"{n:03d}.json", record)
            return record

    try:
        rows = await asyncio.gather(*(one(i, t) for i, t in enumerate(tasks)))
    finally:
        await models.close()
    cells = []
    for key in REFERENCE:
        for phase in ("target", "near"):
            for ref in (False, True):
                for attr in (False, True):
                    samples = [
                        r
                        for r in rows
                        if (r["case"], r["phase"], r["reference"], r["attributes"])
                        == (key, phase, ref, attr)
                    ]
                    cells.append(
                        dict(
                            case=key,
                            phase=phase,
                            reference=ref,
                            attributes=attr,
                            hits=sum(r["match"] for r in samples),
                            errors=sum(bool(r["error"]) for r in samples),
                            hashes=len(
                                {
                                    c["request_sha256"]
                                    for r in samples
                                    for c in r["calls"]
                                }
                            ),
                        )
                    )
    calls = [c for r in rows for c in r["calls"]]
    summary = dict(
        cells=cells,
        calls=len(calls),
        tokens=sum(c.get("input", 0) + c.get("output", 0) for c in calls),
        errors=sum(bool(r["error"]) for r in rows),
    )
    write(root / "summary.json", summary)
    print({k: v for k, v in summary.items() if k != "cells"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
