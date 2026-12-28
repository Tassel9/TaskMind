"""Offline transcript replay. Check stored state independently of answer text."""

import argparse
import itertools
import json
import tempfile
from pathlib import Path

from app.memory.facts import Fact, TemporaryFact, _validate_batch
from app.memory.ledger import FactLedger


def parse(reply, text):
    try:
        return _validate_batch(reply, text)
    except TemporaryFact:
        return ()


def state(path, stage, book):
    data = json.loads(path.read_bytes())
    row = data["case"]
    raw = [
        c["content"]
        for c in json.loads(path.with_suffix(".calls.json").read_bytes())
        if c["role"] == "extract"
    ]
    texts = row["history"]
    if row.get("parallel"):
        # Concurrent calls are recorded in completion order. Recover the mapping
        # only if quotes identify a unique assignment (duplicates are equivalent).
        options = {}
        for perm in itertools.permutations(raw):
            try:
                mapping = {
                    str(i): parse(r, t)
                    for i, (r, t) in enumerate(zip(perm, texts, strict=True))
                }
            except ValueError:
                continue
            options[tuple(mapping.values())] = mapping
        if len(options) > 1:
            # Identical source texts can produce different labels. In that case
            # recover the recorded child ID from the stored provenance mapping.
            options = {
                k: v
                for k, v in options.items()
                if all(
                    Fact.model_validate(r["fact"]) in v[sid]
                    for r in data["stored"]
                    for sid in r["sources"]
                )
            }
        if len(options) != 1:
            raise ValueError(f"Ambiguous source assignment: {path.stem}")
        t = book.begin("parent", {str(i): text for i, text in enumerate(texts)})
        book.commit(t, next(iter(options.values())))
    else:
        for i, (r, text) in enumerate(zip(raw, texts, strict=True)):
            t = book.begin(str(i), {str(i): text})
            book.commit(t, {str(i): parse(r, text)})
    if stage == 3:
        assert book.grouped() == data["before"]
    for i in row.get("withdraw", []):
        book.withdraw(str(i))
    view = book.records()
    if stage == 3:
        return book.grouped() == data["after"]
    if stage == 4:
        return [[r.version, r.fact.model_dump()] for r in view] == data["records"]
    current = [{"fact": r.fact.model_dump(), "sources": list(r.sources)} for r in view]
    return current == data["stored"] and list(map(list, book.conflicts())) == data.get(
        "conflicts", []
    )


def disputes(path):
    data = json.loads(path.read_bytes())
    props = {
        k: tuple(Fact.model_validate(v) for v in vs)
        for k, vs in data["proposals"].items()
    }
    src = {str(i): text for i, text in enumerate(data["case"]["history"])}
    result = {"recorded": bool(data["conflicts"])}
    for mode in ["siblings", "forward", "reversed"]:
        with tempfile.TemporaryDirectory() as tmp:
            book = FactLedger(Path(tmp), "concurrent")
            if mode == "siblings":
                book.commit(book.begin("batch", src), props)
            else:
                tickets = {i: book.begin(i, {i: v}) for i, v in src.items()}
                for i in reversed(src) if mode == "reversed" else src:
                    book.commit(tickets[i], {i: props[i]})
            records, blocked = book.view()
            # The second case also contains one independent standby.
            result[mode] = (
                len(blocked) == 1
                and len(records) == len(src) - 2
                and (not records or records[0].fact.value == "PAY65")
            )
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    report = {"same_state": {}, "conflicts": {}}
    for n in [1, 3, 4, 5]:
        for path in sorted((args.root / "release" / f"final{n}").glob("*-??.json")):
            with tempfile.TemporaryDirectory() as tmp:
                report["same_state"][path.stem] = state(
                    path, n, FactLedger(Path(tmp), "replay")
                )
    for run in [
        "s2",
        "s2b",
        "s2parents",
        "final2",
        "verified/final2",
        "release/final2",
        "review/final2",
    ]:
        for path in sorted((args.root / run).glob("mem2-0[56].json")):
            report["conflicts"][run + "/" + path.stem] = disputes(path)
    assert len(report["same_state"]) == 54
    args.out.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf8"
    )


if __name__ == "__main__":
    main()
