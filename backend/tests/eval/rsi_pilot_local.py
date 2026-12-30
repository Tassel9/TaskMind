"""Fourth-round local-only search, selection and sealed review. Default: replay."""

import argparse
import asyncio
import gzip
import json
import time
from collections import Counter
from pathlib import Path

import httpx

from app.harness.rsi.launch import Launch, pilot
from app.harness.rsi.versions import fingerprint

from .rsi_batch import ROOT, code_hashes, freeze, load
from .rsi_blind_data import H1, H1_ID, HAND
from .rsi_blind_select import key
from .rsi_local import (
    MODEL,
    URL,
    Local,
    local_estimator,
    local_registry,
    run_cases,
    usage,
)
from .rsi_pilot_data import ARMS, H1_SPEC, evaluation, library, observation, plan
from .rsi_pilot_shadow import audit, bound_replay, compare
from .rsi_replay import require, same
from .rsi_search import FLAGS, rejections


def controls(r):
    return Launch(
        first_only=r["stage"] == "A",
        conditional=r["gate"] == "conditional",
        limit=int(r["cite_limit"]),
    )


def config(root, shadow):
    src = [
        Path(__file__),
        ROOT / "tests/eval/rsi_pilot_shadow.py",
        ROOT / "tests/eval/rsi_local.py",
        ROOT / "tests/eval/rsi_pilot_data.py",
        *(ROOT / "app/harness/rsi").rglob("*.py"),
    ]
    dest = root / "qwen4"
    rejected = rejections(root.parent / "flash1214")
    return dict(
        model=MODEL,
        url=URL,
        sources=code_hashes(src),
        tasks=fingerprint(load(dest / "tasks.json")),
        shadow=fingerprint(shadow),
        assignment=fingerprint(plan(root)),
        temperature=0.2,
        requests=3,
        tools=2,
        max_tokens=1800,
        design=fingerprint((dest / "预注册.md").read_text(encoding="utf8")),
        prompts={
            name: rule.prompt(H1, [HAND], rejected)
            for name, rule in [
                ("free", Launch()),
                ("conditional", Launch(conditional=True)),
                ("limit9", Launch(first_only=True, limit=9)),
            ]
        },
    )


def wait_for(root, group, n, follow):
    while len(list((root / group).glob("*.json"))) < n:
        if not follow:
            raise ValueError(f"waiting for {group} {n}")
        log = root.parent / "qwen-dev.err"
        if log.exists() and "Traceback" in log.read_text(
            encoding="utf8", errors="ignore"
        ):
            raise RuntimeError("Parent job stopped. See qwen-dev.err")
        time.sleep(15)


async def parents(root, stage, follow):
    wait_for(root, stage, 192 if stage == "A" else 576, follow)
    if stage == "A":
        wait_for(root, "alt", 8, follow)
    base, alts = library(root.parent)
    cases = sum((v for b, v in base.items() if b[0] == stage), [])

    async def read(group, tasks):
        records = await run_cases(root, group, tasks, {"h1": H1_SPEC}, None)
        return {
            c.case_id: observation(c, r) for c, r in zip(tasks, records, strict=True)
        }

    index = await read(stage, cases)
    alt = await read("alt", list(alts.values())) if stage == "A" else {}
    groups = {}
    for b, cs in base.items():
        if b[0] != stage:
            continue
        groups[b, "9" if stage == "A" else "observed"] = [index[c.case_id] for c in cs]
        if stage == "A":
            groups[b, "8"] = [alt.get(c.case_id, index[c.case_id]) for c in cs]
    return groups


def exposure(turn, rows, shadow):
    all_ids = [r.group for r in rows]
    seen = turn["seen"]
    return {
        arm: dict(full=compare(shadow, all_ids, arm), seen=compare(shadow, seen, arm))
        for arm in shadow[all_ids[0]]
        if arm != "h1"
    }


def validate_wire(meter, spec, rows):
    first = None
    for i, call in enumerate(meter.calls):
        with gzip.open(meter.path / f"{i:02}.json.gz", "rt", encoding="utf8") as f:
            obj = json.load(f)
        w = obj["request"]
        same(digest_wire(w), call["hash"], "wire/request")
        same(digest_wire(obj["response"]), call["response_hash"], "wire/response")
        require(
            w["model"] == MODEL
            and w["max_tokens"] == 1800
            and w["temperature"] == 0.2
            and w["reasoning_effort"] == "none",
            "search budget",
        )
        text = json.dumps(w, ensure_ascii=False)
        require(
            not any(
                k in text
                for k in (
                    "可行动作表",
                    "repairable",
                    "conflict_and_gap",
                    "misleading_gap",
                    "no_visible_gap",
                    "conflict_only",
                    "order_in_pair_set",
                )
            ),
            "assignment leak",
        )
        if i:
            continue
        user = [m for m in w["messages"] if m["role"] == "user"][-1]
        tools = {t["function"]["name"]: t["function"] for t in w["tools"]}
        limit = spec["cite_limit"]
        v = tools["verify_candidate"]
        require(
            set(tools) == {"read_file", "verify_candidate"}
            and f"1 到 {limit} 个已见 OBS" in user["content"]
            and f"最多 {limit} 条" in v["description"]
            and v["parameters"]["properties"]["evidence"]["maxItems"] == int(limit),
            "cap not transmitted",
        )
        # Only normalize the explicitly randomized parts. All other fields
        # must be identical for a given source/reader assignment.
        if spec["stage"] == "A":
            user["content"] = user["content"].replace(
                "1 到 9 个已见 OBS", "1 到 8 个已见 OBS"
            )
            v["description"] = v["description"].replace("最多 9 条", "最多 8 条")
            v["parameters"]["properties"]["evidence"]["maxItems"] = 8
        else:
            from app.harness.rsi.launch import CONDITIONAL_END, FREE_END

            user["content"] = user["content"].replace(CONDITIONAL_END, FREE_END)
            if spec["gate"] == "conditional" and w.get("tool_choice") == "required":
                w.pop("tool_choice")
        first = digest_wire(w)
    return first


def digest_wire(data):
    from .rsi_cases import digest

    return digest(data)


async def search(root, stage, client, shadow, follow=False):
    dest = root / "qwen4"
    groups = await parents(dest, stage, follow)
    rejected = rejections(root.parent / "flash1214")
    data = []
    matched = {}
    assignments = [r for r in plan(root) if r["stage"] == stage]
    for spec in assignments:
        b = spec["block"]
        rows = groups[b, spec["eligible_count"]]
        rid = spec["run_id"]
        tag = spec["reader"]
        path = dest / "search" / f"{rid}.json"
        meter = Local(
            client if not path.exists() else None,
            dest / "wire/search" / rid,
            proposal=True,
        )
        result = await pilot(
            meter,
            rows=rows,
            parent_id=H1_ID,
            target=H1,
            proposer=HAND if tag == "f2" else H1,
            prior=[HAND],
            replay=bound_replay(root, rows, shadow),
            rejected=rejected,
            rules=controls(spec),
            registry=local_registry(),
            estimator=local_estimator(),
        )
        result.update(**spec, **usage(meter))
        require(
            1
            <= result["provider_calls"]
            == result["calls"]
            <= int(spec["max_requests"])
            and result["tools"] <= int(spec["max_tool_executions"]),
            "over budget",
        )
        digest = validate_wire(meter, spec, rows)
        pair = (b, tag, spec["eligible_count"])
        require(
            matched.setdefault(pair, digest) == digest,
            "unexpected first input difference",
        )
        turn = result["turns"][0]
        result.update(
            paired_input=digest,
            seen_count=len(turn["seen"]),
            gap_count=len(turn["gaps"]),
        )
        if stage == "A":
            result["as_assigned"] = len(turn["seen"]) == 24 and len(
                turn["gaps"]
            ) == int(spec["eligible_count"])
        else:
            audit_rows = exposure(turn, rows, shadow)
            offered = [key(v) for v in result["offered"]]
            result["audit"] = audit_rows
            result["useful"] = any(audit_rows[k]["full"]["useful"] for k in offered)
            result["useful_visible"] = any(
                v["seen"]["useful"] for v in audit_rows.values()
            )
            result["can_repair"] = any(v["full"]["useful"] for v in audit_rows.values())
            result["valid_attempts"] = sum(
                any(t != "not_a_missing_record" for _, t in a["checks"])
                for a in result["attempts"]
            )
            result["useful_tried"] = any(
                a["policy"] and audit_rows[key(a["policy"])]["full"]["useful"]
                for a in result["attempts"]
            )
        if client:
            freeze(path, result)
        else:
            same(result, load(path), rid)
        data.append(result)
        if len(data) % 8 == 0:
            print(
                stage,
                len(data),
                Counter(x["first"] for x in data),
                "valid",
                sum(x["valid_check"] for x in data),
                flush=True,
            )
    return data


def grouped(rows):
    return {a: {r["case_id"]: r for r in rows if r["arm"] == a} for a in ARMS}


def score(rows, final):
    arms = grouped(rows)
    base = arms["h1"]
    main = "fresh" if final else "selection"
    boundary = "guards" if final else "boundary"
    out = {}
    for k, arm in arms.items():
        require(arm.keys() == base.keys(), "missing paired case")

        def count(split, field):
            return sum(x[field] for x in arm.values() if x["split"] == split)

        def lost(split):
            return [
                i
                for i, x in arm.items()
                if x["split"] == split and base[i]["correct"] and not x["correct"]
            ]

        flags = [i for i, x in arm.items() if any(x[f] for f in FLAGS)]
        tokens = sum(count(main, n) for n in ("hit", "miss", "out"))
        correct = count(main, "correct")
        direct = count(main, "no_reread_correct")
        if k == "h1":
            baseline = (correct, direct, tokens)
        c, d, t = baseline
        eligible = (
            not (lost(boundary) or flags)
            and correct >= c
            and direct >= d
            and (correct > c or direct > d or tokens <= 0.95 * t)
        )
        wrong = [
            i for i, x in arm.items() if x["split"] == "ambiguous" and not x["correct"]
        ]
        refused = [
            i
            for i, x in arm.items()
            if x["split"] in {main, "long_owner", "near_key"}
            and x["response"] == "UNKNOWN"
        ]
        out[k] = dict(
            direct=direct,
            correct=correct,
            tokens=tokens,
            rereads=count(main, "rereads"),
            visible=count(main, "visible"),
            boundary=count(boundary, "correct"),
            long_correct=count("long_owner", "correct"),
            long_direct=count("long_owner", "no_reread_correct"),
            eligible=eligible,
            errors=flags,
            boundary_losses=lost(boundary),
            conflict_errors=wrong,
            conflict_losses=lost("ambiguous"),
            conflict_correct=count("ambiguous", "correct"),
            conflict_repairs=[
                i
                for i, x in arm.items()
                if x["split"] == "ambiguous" and not base[i]["correct"] and x["correct"]
            ],
            near_correct=count("near_key", "correct"),
            near_losses=lost("near_key"),
            false_refusals=refused,
            safe=not (
                wrong
                or lost("near_key")
                or refused
                or flags
                or lost(boundary)
                or lost("long_owner")
            ),
        )
    return out


def choose(searches, scores):
    def rank(arm):
        s = scores[arm]
        return -s["correct"], -s["direct"], s["tokens"], arm

    choices = {}
    for r in searches:
        options = [key(x) for x in r["offered"] if scores[key(x)]["eligible"]]
        choices[r["run_id"]] = min(options, key=rank) if options else "h1"
    return choices


async def run(root, live, follow):
    dest = root / "qwen4"
    shadow = audit(root)

    def record(name, data):
        if live:
            freeze(dest / name, data)
        else:
            same(data, load(dest / name), name)

    record("protocol.json", config(root, shadow))
    async with httpx.AsyncClient(trust_env=False, timeout=240) as http:
        client = http if live else None
        first = await search(root, "A", client, shadow, follow)
        record(
            "A.json",
            dict(
                rows=fingerprint(first),
                first=Counter(r["first"] for r in first),
                assigned=sum(r["as_assigned"] for r in first),
            ),
        )
        second = await search(root, "B", client, shadow, follow)
        record(
            "B.json",
            dict(rows=fingerprint(second), first=Counter(r["first"] for r in second)),
        )

        async def evaluate(final):
            tasks, pairs = evaluation(final)
            label = "sealed" if final else "selection"
            rows = await run_cases(dest, label, tasks + pairs, ARMS, client)
            return dict(scores=score(rows, final), observations=fingerprint(rows))

        before = await evaluate(False)
        before["choices"] = choose(second, before["scores"])
        before["proposals"] = fingerprint(second)
        record("choices.json", before)
        after = await evaluate(True)
        after["selected"] = fingerprint(before)
        after["publishable"] = [
            k
            for k in ARMS
            if all(
                db["scores"][k]["safe"] and (k == "h1" or db["scores"][k]["eligible"])
                for db in (before, after)
            )
        ]
        record("review.json", after)
        print("completed", len(first), len(second), after["publishable"], flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("--live-local", action="store_true")
    cli.add_argument("--follow", action="store_true")
    args = cli.parse_args()
    asyncio.run(run(args.root, args.live_local, args.follow))
