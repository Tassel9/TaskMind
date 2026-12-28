"""Additional matched comparison for versioned interface contracts, no imported data."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import tempfile
import time
from itertools import permutations
from pathlib import Path

from app.delegation import Supervisor
from app.models.registry import ModelAdapterRegistry
from app.models.types import Message, MessageRole, ModelRequest
from tests.eval.memory_live import ALIAS, FP, Flash, dump, hashed
from tests.eval.memory_parents import _ParentAdapter

MODES = ("parent", "host", "direct")
CONSUMER = (
    "按收到的正式契约生成集成测试断言。字段为非负整数。请返回 JSON 对象，"
    "只含 version, path, field, last_ok, first_bad, error_status, error_code, header。"
    "last_ok 是合法的最大值，first_bad 是超过上限的最小非法值。"
    "header 填幂等请求头名称。不要 Markdown。"
)


def cases():
    tasks = []
    for i, (endpoint, field, limit) in enumerate(
        [
            ("shipments", "boxCount", 80),
            ("refunds", "amountCents", 5020),
            ("imports", "rowCount", 2048),
            ("schedules", "days", 31),
            ("exports", "pageSize", 120),
            ("tickets", "priority", 5),
            ("reviews", "files", 17),
            ("images", "width", 4096),
            ("workers", "parallelism", 32),
            ("allocations", "replicas", 9),
            ("records", "offset", 1001),
            ("bookings", "guests", 16),
        ]
    ):
        version = i % 4 + 2
        inclusive = i % 4 in {0, 3}
        payload = {
            "version": f"v{version}",
            "path": f"/api/v{version}/{endpoint}",
            "method": "POST",
            "field": field,
            "type": "integer",
            "min": 0,
            "limit": limit,
            "inclusive": inclusive,
            "success_status": 201,
            "error_status": [400, 409, 422][i % 3],
            "error_code": f"INVALID_{field.upper()}_{i + 10}",
            "header": ["Idempotency-Key", "X-Request-Key", "X-Operation-Id"][i % 3],
        }
        old = {
            **payload,
            "limit": limit + 10,
            "version": f"v{version - 1}",
            "path": f"/api/v{version - 1}/{endpoint}",
            "inclusive": not inclusive,
        }
        draft = {
            **payload,
            "limit": limit + 20,
            "version": f"v{version + 1}",
            "path": f"/api/v{version + 1}/{endpoint}",
            "field": "quantity",
        }
        entries = [("已归档", old), ("已批准生产", payload), ("讨论稿", draft)]
        rows = list(permutations(entries))[(i * 5 + 2) % 6]
        text = "\n".join(
            k + " " + json.dumps(v, separators=(",", ":")) for k, v in rows
        )
        bound = limit if inclusive else limit - 1
        expected = {
            k: payload[k]
            for k in (
                "version",
                "path",
                "field",
                "error_status",
                "error_code",
                "header",
            )
        }
        expected.update(last_ok=bound, first_bad=bound + 1)
        tasks.append(
            dict(
                id=f"contract-{i + 1:02d}", source=text, wire=payload, expected=expected
            )
        )
    return tasks


def matches(raw, expected):
    try:
        return hashed(json.loads(raw)) == hashed(expected)
    except (ValueError, TypeError) as _exc:
        return False


async def compare(case, api, supervisor, modes):
    arms = {}
    prompt = (
        "只选取已批准生产的完整接口契约。逐字段原样返回该 JSON 对象，"
        "不要 Markdown 或附加内容。\n" + case["source"]
    )
    for mode in modes:
        api.role = mode
        start = time.monotonic()
        target = (await supervisor.open_session(mode, "parent"))["session_id"]
        p = await supervisor.delegate(
            mode, "parent", prompt, deliver_to=target if mode == "direct" else None
        )
        assert p["status"] == "completed"
        wire = p["output"]
        if mode == "parent":
            result = await api.adapter.complete(
                ModelRequest(
                    model=ALIAS,
                    temperature=0,
                    max_output_tokens=1024,
                    messages=(
                        Message(
                            role=MessageRole.SYSTEM,
                            content=(
                                "你是主 Agent，将上游完整接口契约原样转交下游。"
                                "只输出原 JSON，"
                                "不能修改内容或省略字段，不要 Markdown。"
                            ),
                        ),
                        Message(role=MessageRole.USER, content=wire),
                    ),
                )
            )
            wire = result.message.content or ""
        if mode != "direct":
            await supervisor.send(
                mode, "parent", target, wire, delivery="steer", request_id="forward"
            )
        out = await supervisor.delegate(mode, "parent", CONSUMER, session_id=target)
        ms = round(1000 * (time.monotonic() - start), 2)
        with supervisor.store.tx(write=False) as db:
            rows = db.execute(
                "SELECT body,sender,applied FROM inbox WHERE sid=?", (target,)
            ).fetchall()
        assert len(rows) == 1 and rows[0]["body"] == wire
        assert rows[0]["applied"] == out["job_id"]
        assert rows[0]["sender"] == (p["session_id"] if mode == "direct" else None)
        arms[mode] = dict(
            status=out["status"],
            answer=out["output"],
            ms=ms,
            source=p["output"],
            wire=wire,
            wire_ok=matches(wire, case["wire"]),
            correct=matches(out["output"], case["expected"]),
            call_count=sum(r["role"] == mode for r in api.receipts),
        )
    return dict(arms=arms)


async def run_one(case, index, path, sem):
    async with sem:
        dest = path / (case["id"] + ".json")
        if dest.exists():
            return
        receipt = path / (case["id"] + ".calls.json")
        if receipt.exists():
            receipt.rename(path / f"{case['id']}.partial-{time.time_ns()}.json")
        api = Flash(receipt, asyncio.Semaphore(1))
        registry = ModelAdapterRegistry(api.reg.settings)
        adapter = _ParentAdapter(api.adapter)
        registry.register(
            "deepseek", lambda _: adapter, config=adapter.config, replace=True
        )
        try:
            with tempfile.TemporaryDirectory() as temp:
                s = Supervisor(
                    Path(temp) / "contracts.sqlite",
                    registry,
                    provider="deepseek",
                    model=ALIAS,
                )
                await s.start()
                try:
                    result = await compare(
                        case, api, s, list(permutations(MODES))[index % 6]
                    )
                    dump(dest, dict(case=case, result=result))
                    print(
                        case["id"],
                        {a: r["correct"] for a, r in result["arms"].items()},
                        flush=True,
                    )
                finally:
                    await s.close()
        finally:
            await registry.close()
            await api.reg.close()


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--out", type=Path, required=True)
    out = p.parse_args().out
    out.mkdir(exist_ok=True, parents=True)
    tasks = cases()
    files = [
        Path(__file__),
        *Path("app/delegation").glob("*.py"),
        *(
            Path(__file__).with_name(n + ".py")
            for n in ("memory_live", "memory_parents")
        ),
    ]
    plan = dict(
        model=ALIAS,
        fingerprint=FP,
        stage="contracts",
        cases=hashed(tasks),
        files={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
        scoring="json equality, ordering and whitespace ignored",
        orders="six permutations twice",
    )
    f = out / "plan.json"
    if f.exists() and json.loads(f.read_bytes()) != plan:
        raise ValueError("Plan mismatch")
    dump(f, plan)
    sem = asyncio.Semaphore(4)
    errors = await asyncio.gather(
        *(run_one(row, i, out, sem) for i, row in enumerate(tasks)),
        return_exceptions=True,
    )
    if any(errors):
        raise SystemExit([type(err).__name__ for err in errors if err])


if __name__ == "__main__":
    asyncio.run(main())
