"""python -m app.harness --db taskmind.db --groups development.json"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .development import observe, recommend
from .mining import unique_roots


class DevelopmentRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    run_id: str = Field(min_length=1)
    group: str = Field(min_length=1)
    injected: bool = False


async def analyze(db: Path, groups: Path) -> dict:
    if not db.is_file():
        raise ValueError("missing database")
    entries = TypeAdapter(list[DevelopmentRun]).validate_json(groups.read_bytes())
    samples = []
    for row in entries:
        item = await observe(db, row.run_id, group=row.group, injected=row.injected)
        if item is not None:
            samples.append(item)
    return {
        "requested": len(entries),
        "unavailable": len(entries) - len(samples),
        "samples": [row.export() for row in unique_roots(samples)],
        "proposal": recommend(samples),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m app.harness", description="Analyze explicit development runs"
    )
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument(
        "--groups",
        type=Path,
        required=True,
        help="JSON array of objects with run_id, group and optional injected",
    )
    args = parser.parse_args()
    try:
        report = asyncio.run(analyze(args.db, args.groups))
    except (OSError, ValueError):
        parser.error("Cannot read database or development groups")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
