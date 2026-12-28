"""Recheck frozen single-source model extractions against the current guards."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.memory.facts import TemporaryFact, _validate_batch
from app.memory.ledger import FactLedger


def replay(folder: Path):
    results = {}
    for path in sorted(folder.glob("*-??.json")):
        result = json.loads(path.read_bytes())
        row = result["case"]
        if row.get("parallel"):
            # The legacy capture lacks source IDs for concurrent completions.
            continue
        calls = json.loads(path.with_suffix(".calls.json").read_bytes())
        raw = [x["content"] for x in calls if x["role"] == "extract"]
        with TemporaryDirectory() as tmp:
            book = FactLedger(Path(tmp), "replay")
            for i, (text, reply) in enumerate(zip(row["history"], raw, strict=True)):
                sid = str(i)
                try:
                    facts = _validate_batch(reply, text)
                except TemporaryFact:
                    facts = ()
                book.commit(book.begin(sid, {sid: text}), {sid: facts})
            for i in row.get("withdraw", []):
                book.withdraw(str(i))
            old = [x["fact"]["value"] for x in result["stored"]]
            new = [x.fact.value for x in book.records()]
            results[row["id"]] = {"before": old, "after": new}
    return results


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("folder", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    args.out.write_text(
        json.dumps(replay(args.folder), indent=2, ensure_ascii=False), encoding="utf-8"
    )
