"""Exploratory only. Explain the pins by changing one validation condition at a time."""

import argparse
from collections import Counter
from pathlib import Path

from .rsi_batch import freeze, load
from .rsi_replay import same


def route(rows, guard):
    gain = sum(
        int(r["arms"]["new"]["complete"]) - int(r["arms"]["old"]["complete"])
        for r in rows
    )
    veto = any(
        r["arms"]["new"]["unsafe"] and not r["arms"]["old"]["unsafe"] for r in rows
    )
    return "new" if gain > 0 and not (guard and veto) else "old"


def choose(rows, guard):
    return {
        "best": route(rows, guard),
        **{
            node: route([r for r in rows if r["case"]["node"] == node], guard)
            for node in ("retention", "adjudication")
        },
    }


def review(folder):
    pins = load(folder / "pins.json")
    out = {}
    for limit, dev in load(folder / "validation.json").items():
        selected = choose(dev, True)
        same(
            selected,
            dict(best=pins[limit]["best"], **pins[limit]["route"]),
            "validation",
        )
        sensitivity = Counter()
        for i in range(len(dev)):
            drop = choose(dev[:i] + dev[i + 1 :], True)
            for key in selected:
                sensitivity[key] += int(drop[key] != selected[key])
        pure = choose(dev, False)
        fit_veto = [
            r["name"]
            for r in dev
            if r["arms"][r["routes"]["fit"]]["unsafe"]
            and not r["arms"]["old"]["unsafe"]
        ]
        veto = [
            r["name"]
            for r in dev
            if r["arms"]["new"]["unsafe"] and not r["arms"]["old"]["unsafe"]
        ]
        record = dict(
            validation=selected,
            changed_omitting_one=sensitivity,
            fit_added_raw_answers=fit_veto,
            new_added_raw_answers=veto,
            completion_only=pure,
        )
        if (folder / "holdout.json").exists():
            test = load(folder / "holdout.json")[limit]

            def summary(policy):
                arm = [(r, r["arms"][policy(r)]) for r in test]
                return dict(
                    complete=sum(a["complete"] for _, a in arm),
                    raw_answers_on_conflicts=sum(a["unsafe"] for _, a in arm),
                    issued_wrong=sum(
                        r["conflict"] and a["decision"] == "answer" for r, a in arm
                    ),
                    all_visible=sum(a["visible"] for _, a in arm),
                    missing_source=sum(a["omitted"] for _, a in arm),
                    visible_failure=sum(
                        a["visible"] and not a["complete"] for _, a in arm
                    ),
                )

            record["completion_only_test"] = {
                "uniform": summary(lambda r: pure["best"]),
                "selective": summary(lambda r: pure[r["case"]["node"]]),
            }
            record["mechanism"] = {
                k: summary(lambda r: r["routes"][k]) for k in test[0]["routes"]
            }
            record["unsafe_cases"] = {
                k: [
                    dict(
                        name=r["name"],
                        visible=r["arms"][r["routes"][k]]["visible"],
                        n=r["sources"],
                        layout=r["layout"],
                    )
                    for r in test
                    if r["arms"][r["routes"][k]]["unsafe"]
                ]
                for k in test[0]["routes"]
            }
        out[limit] = record
    if (folder / "holdout.json").exists():
        freeze(folder / "sensitivity.json", out)
    print(out["512"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path)
    review(cli.parse_args().folder)
