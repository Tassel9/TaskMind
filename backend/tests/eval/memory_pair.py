"""Legacy create/CAS control for stage 2, with frozen synthetic proposals."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.memory.facts import Fact
from app.memory.manager import MemoryManager


async def race_reference(
    path: Path,
    proposals: dict[str, tuple[Fact, ...]],
    *,
    creating: bool,
) -> tuple[str, dict]:
    """Race one legacy write per eligible child in an isolated trial directory.

    All writers see the same empty collection or the same project revision.
    The fixture used to provide that revision carries no answer and is omitted
    from grading when untouched. Read the resulting records back from disk.
    """
    frozen = {
        child: "\n".join(
            f"{f.topic} / {f.key} = {f.value} ({f.kind})"
            for f in items
            if isinstance(f, Fact) and f.kind in {"fact", "experience"}
        )
        for child, items in proposals.items()
    }
    manager = MemoryManager(path, embedding=None)
    title, summary = "项目记录", "已确认的项目事实与经验"
    await manager.initialize()
    try:
        if await manager.list() or await manager.list_archived():
            raise ValueError("race_reference needs an isolated, empty memory directory")
        snapshot = None
        if not creating:
            seed = await manager.create(
                title=title, summary=summary, content="尚未填写项目记录。"
            )
            snapshot = await manager.read(seed.id)
            if snapshot is None:
                raise RuntimeError("Missing initial project record")

        async def commit(body: str) -> str:
            if not body:
                return "skipped"
            if snapshot is None:
                created = await manager.create_if_capacity(
                    title=title, summary=summary, content=body
                )
                return "ok" if created is not None else "capacity"
            try:
                await manager.update_if_revision(
                    snapshot.id,
                    expected_revision=snapshot.revision,
                    title=title,
                    summary=summary,
                    content=body,
                    reason="子任务提交项目事实",
                )
            except ValueError as exc:
                if "revision conflict" not in str(exc):
                    raise
                return "revision_conflict"
            return "ok"

        statuses = await asyncio.gather(*(commit(body) for body in frozen.values()))
        persisted = [
            record.content
            for record in await manager.list()
            if snapshot is None or record.revision != snapshot.revision
        ]
        context = "\n".join(persisted)
        retained = context.splitlines()
        attempted = len(statuses) - statuses.count("skipped")
        succeeded = statuses.count("ok")
        return context, {
            "requests": len(statuses),
            "attempted": attempted,
            "succeeded": succeeded,
            "failed": attempted - succeeded,
            "skipped": statuses.count("skipped"),
            "conflicts": statuses.count("revision_conflict"),
            "records": len(persisted),
            "retained": retained,
            "unique_retained": len(set(retained)),
            "duplicates": len(retained) - len(set(retained)),
            "outcomes": dict(zip(frozen, statuses, strict=True)),
        }
    finally:
        await manager.close()
