"""Synthetic live pairs. No workspace data or external tools; opt in with --live."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import tempfile
import time
from pathlib import Path

from app.delegation import Supervisor
from app.models.registry import ModelAdapterRegistry
from tests.eval.delegation_cases import cases
from tests.eval.memory_live import ALIAS, FP, Flash, dump, hashed
from tests.eval.memory_parents import _ParentAdapter

END = "\n只返回要求的一个编号，不要解释，不带标点。"


def score(r, expected):
    return {
        "answer": r["output"],
        "correct": r["status"] == "completed"
        and (r["output"] or "").strip() == expected,
        "status": r["status"],
    }


async def reuse(api, s, case, rev, root):
    source = case["source"] + "\n"
    api.role = "shared"
    first = await s.delegate("test", "first", source + case["q1"] + END)
    assert first["status"] == "completed"
    arms = {}
    for mode in ["reuse", "resend"] if rev else ["resend", "reuse"]:
        api.role = mode
        prompt = ("" if mode == "reuse" else source) + case["q2"] + END
        start = time.monotonic()
        result = await s.delegate(
            "test",
            "next",
            prompt,
            session_id=first["session_id"] if mode == "reuse" else None,
        )
        arms[mode] = {
            **score(result, case["a2"]),
            "chars": len(prompt),
            "ms": round((time.monotonic() - start) * 1000, 2),
        }
    return dict(first=score(first, case["a1"]), arms=arms)


async def update(api, s, case, rev, root):
    arms = {}
    for mode in ["steer", "queue"] if rev else ["queue", "steer"]:
        api.role = mode
        # Fix the intervention at the API-response / SQLite-publication boundary.
        returned = asyncio.Event()
        release = asyncio.Event()
        original = s._infer
        current = {}

        async def pause(entry, work):
            r = await original(entry, work)
            if not returned.is_set():
                current.update(entry)
                current["draft"] = r[0]
                returned.set()
                await release.wait()
            return r

        s._infer = pause
        start = time.monotonic()
        try:
            async with asyncio.TaskGroup() as tasks:
                first = tasks.create_task(s.delegate(mode, "r1", case["initial"] + END))
                await asyncio.wait_for(returned.wait(), 60)
                sid = current["session_id"]

                async def post():
                    return await s.send(
                        mode,
                        "r1",
                        sid,
                        case["update"] + END,
                        delivery=mode,
                        request_id="same",
                    )

                replies = await asyncio.gather(post(), post(), post())
                assert len({r["message_id"] for r in replies}) == 1
                release.set()
            r = first.result()
            if mode == "queue":
                r = await s.delegate(
                    mode, "r2", "按所附更正回答最新问题。" + END, session_id=sid
                )
            ms = (time.monotonic() - start) * 1000
            inbox = await s.inbox(mode)
            applied = await post()
            assert len(inbox) == (1 if mode == "steer" else 2)
            assert applied["status"] == "applied"
            assert not await s.inbox(mode, after=inbox[-1]["seq"])
            arms[mode] = {
                **score(r, case["a2"]),
                "ms": round(ms, 2),
                "draft": current["draft"],
                "stale": sum(
                    (row["output"] or "").strip() == case["a1"] for row in inbox
                ),
                "receipts": len(inbox),
                "delivery_attempts": len(replies),
                "applied": 1,
            }
        finally:
            release.set()
            s._infer = original
    return dict(arms=arms)


async def recover(api, s, case, rev, root):
    import os
    import sys

    arms = {}
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "SYSTEMDRIVE", "USERPROFILE"}
    }
    env.update(PYTHONPATH=str(Path.cwd()), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    for mode in ["volatile", "durable"] if rev else ["durable", "volatile"]:
        path = root / mode
        path.mkdir()
        (path / "isolated-probe").touch()
        api.role = mode
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "tests.eval.delegation_fault",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=path,
            env=env,
        )
        stdout, err = await child.communicate(
            json.dumps(
                dict(
                    arm=mode, initial=case["initial"] + END, update=case["update"] + END
                )
            ).encode()
        )
        if child.returncode != 23:
            raise RuntimeError(err.decode(errors="replace")[-300:])
        captured = json.loads(stdout)
        assert captured["ack"]["status"] == "accepted"
        entry = captured["entry"]
        sid = entry["session_id"]
        job = entry["job_id"]
        restarted = Supervisor(
            path / "jobs.sqlite", s.registry, provider="deepseek", model=ALIAS
        )
        await asyncio.sleep(0.55)
        before = time.monotonic()
        await restarted.start()
        try:
            result = await restarted.wait("owner", job, timeout=20)
            ms = (time.monotonic() - before) * 1000
            assert result["attempts"] == 2 and result["run_id"] != entry["run_id"]
            try:
                restarted.store.finish(job, entry["run_id"], "obsolete", {})
            except RuntimeError:
                pass
            else:
                raise AssertionError("Stale commit accepted")
            receipt = await restarted.inbox("owner")
            assert len(receipt) == 1 and receipt[0]["output"] == result["output"]
            retry = await restarted.spawn(
                "owner", "parent", case["initial"] + END, request_id="job"
            )
            assert retry == result
            arms[mode] = {
                **score(result, case["a2"]),
                "ms": round(ms, 2),
                "receipts": len(receipt),
                "attempts": result["attempts"],
                "rejected_late": True,
            }
            if mode == "volatile":
                api.role = "replay"
                again = await restarted.delegate(
                    "owner", "manual", case["update"] + END, session_id=sid
                )
                arms["replay"] = score(again, case["a2"])
            else:
                ack = await restarted.send(
                    "owner",
                    "parent",
                    sid,
                    case["update"] + END,
                    delivery="steer",
                    request_id="m",
                )
                assert ack["status"] == "applied"
        finally:
            await restarted.close()
    return dict(arms=arms)


async def route(api, s, case, rev, root):
    from itertools import permutations

    from app.models.types import Message, MessageRole, ModelRequest

    arms = {}
    # All six arm orders occur twice in the main set. Independent live calls.
    index = int(case["id"].split("-")[-1]) - 1
    modes = list(permutations(("parent", "host", "direct")))[index % 6]
    for mode in modes:
        api.role = mode
        owner = "case-" + mode
        start = time.monotonic()
        target = (await s.open_session(owner, "parent"))["session_id"]
        p = await s.delegate(
            owner,
            "parent",
            case["source"] + "\n" + case["producer"] + END,
            deliver_to=target if mode == "direct" else None,
        )
        assert p["status"] == "completed"
        wire = p["output"]
        if mode == "parent":
            r = await api.adapter.complete(
                ModelRequest(
                    model=ALIAS,
                    temperature=0,
                    max_output_tokens=64,
                    messages=(
                        Message(
                            role=MessageRole.SYSTEM,
                            content=(
                                "你是主 Agent，负责把上游子任务的结果原样转交下游。"
                                "只输出收到的编号，不得增删内容。"
                            ),
                        ),
                        Message(role=MessageRole.USER, content=wire),
                    ),
                )
            )
            wire = r.message.content or ""
        if mode != "direct":
            await s.send(
                owner, "parent", target, wire, delivery="steer", request_id="forward"
            )
        out = await s.delegate(
            owner, "parent", case["consumer"] + END, session_id=target
        )
        elapsed = round((time.monotonic() - start) * 1000, 2)
        with s.store.tx(write=False) as db:
            items = db.execute(
                "SELECT body,sender,applied FROM inbox WHERE sid=?", (target,)
            ).fetchall()
        assert (
            len(items) == 1
            and items[0]["body"] == wire
            and items[0]["applied"] == out["job_id"]
        )
        assert items[0]["sender"] == (p["session_id"] if mode == "direct" else None)
        arms[mode] = {
            **score(out, case["expected"]),
            "ms": elapsed,
            "wire": wire,
            "wire_ok": wire.strip() == case["wire"],
            "source": p["output"],
            "call_count": sum(r["role"] == mode for r in api.receipts),
        }
    return dict(arms=arms)


async def run_case(stage, case, out, sem, rev):
    sid = case["id"]
    path = out / (sid + ".json")
    if path.exists():
        return
    calls = out / (sid + ".calls.json")
    if calls.exists():
        calls.rename(out / f"{sid}.partial-{time.time_ns()}.json")
    api = Flash(calls, sem)
    adapter = _ParentAdapter(api.adapter)
    registry = ModelAdapterRegistry(api.reg.settings)
    registry.register(
        "deepseek", lambda _: adapter, config=adapter.config, replace=True
    )
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = Supervisor(
                root / "children.sqlite", registry, provider="deepseek", model=ALIAS
            )
            await s.start()
            try:
                kind = (
                    case.get("kind")
                    or {1: "reuse", 2: "update", 3: "recover", 4: "route"}[stage]
                )
                runner = {
                    "reuse": reuse,
                    "update": update,
                    "recover": recover,
                    "route": route,
                }[kind]
                b = await runner(api, s, case, rev, root)
                dump(path, dict(case=case, result=b))
                print(sid, {k: v["correct"] for k, v in b["arms"].items()}, flush=True)
            finally:
                await s.close()
    finally:
        await registry.close()
        await api.reg.close()


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--stage", type=int, required=True, choices=range(1, 6))
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    out = args.out
    out.mkdir(exist_ok=True, parents=True)
    rows = cases(args.stage)
    files = [
        Path(__file__),
        *Path("app/delegation").glob("*.py"),
        Path("app/agents_tools.py"),
        *(
            Path(__file__).with_name(n + ".py")
            for n in (
                "delegation_fault",
                "delegation_cases",
                "memory_live",
                "memory_parents",
            )
        ),
    ]
    plan = dict(
        model=ALIAS,
        fingerprint=FP,
        stage=args.stage,
        cases=hashed(rows),
        files={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
        scoring="exact trimmed code",
        alternate_order=True,
    )
    f = out / "plan.json"
    if f.exists() and json.loads(f.read_bytes()) != plan:
        raise ValueError("Results directory belongs to another plan")
    dump(f, plan)
    sem = asyncio.Semaphore(4)

    async def bounded(i, r):
        async with sem:
            await run_case(args.stage, r, out, asyncio.Semaphore(4), i % 2)

    results = await asyncio.gather(
        *(bounded(i, r) for i, r in enumerate(rows)), return_exceptions=True
    )
    for r, err in zip(rows, results, strict=True):
        if isinstance(err, BaseException):
            import traceback

            print(
                r["id"],
                type(err).__name__,
                [
                    (t.name, t.lineno)
                    for t in traceback.extract_tb(err.__traceback__)[-3:]
                ],
            )
    if any(results):
        raise SystemExit("Incomplete pairs")


if __name__ == "__main__":
    asyncio.run(main())
