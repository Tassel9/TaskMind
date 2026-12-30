"""交付跟进的版本授权。快照只含引用和指纹，业务文件在到期时另行核对。"""

from __future__ import annotations

import hashlib
from collections import defaultdict, deque
from datetime import UTC, datetime
from uuid import uuid4

from .models import ResultGrant, Task, TaskStatus


def matches_result(ref: ResultGrant, task: Task | None) -> bool:
    return bool(
        not ref.revoked
        and task
        and task.delivery
        and task.status is TaskStatus.COMPLETED
        and not task.review_required
        and task.verified_run_id == ref.run_id
        and task.verified_version == ref.version
        and task.verified_artifact_id == ref.artifact_id
        and task.delivery.input_version == ref.input_version
    )


def _fingerprint(task: Task) -> str:
    # 重新打开会更换 binding。要求和结果引用必须仍是确认时的版本。
    return hashlib.sha256(
        task.model_dump_json(
            include={"delivery", "dependencies"},
            exclude={"delivery": {"binding"}},
        ).encode()
    ).hexdigest()


def _reference(task: Task) -> dict:
    assert task.delivery is not None
    return {
        "task_id": task.id,
        "conversation_id": task.owner_conversation_id,
        "expected_revision": task.revision,
        "path": task.delivery.requirement.path,
        "generation": task.delivery.binding,
        "fingerprint": _fingerprint(task),
    }


def _item(task: Task) -> dict:
    delivery = task.delivery
    if not delivery or not task.verified_run_id or not task.verified_version:
        raise ValueError("只可为已核验的交付设置复核。")
    csv = delivery.requirement.csv_sum
    return dict(
        _reference(task),
        input_path=csv.path if csv else None,
        input_version=delivery.input_version,
        version=task.verified_version,
        artifact_id=task.verified_artifact_id,
        run_id=task.verified_run_id,
        dependencies=[edge.producer_id for edge in task.dependencies],
    )


def affected_tasks(graph: dict[str, Task], changed: list[str]) -> list[str]:
    """只沿有效结果引用向下游查找。包括不在读取范围内的其他消费任务。"""
    children = defaultdict(list)
    for task in graph.values():
        if task.status in (TaskStatus.CANCELLED, TaskStatus.FAILED):
            continue
        for edge in task.dependencies:
            if not edge.revoked:
                children[edge.producer_id].append(task.id)
    pending = deque(changed)
    affected = {}
    while pending:
        key = pending.popleft()
        if key not in affected:
            affected[key] = None
            pending.extend(sorted(children[key]))
    return list(affected)


def preview(
    target: dict, graph: dict[str, Task], identity: str, workspace: str
) -> dict:
    """依赖在前，额外受影响的任务单列，后者不授权文件读取。"""
    pending = deque([target["task_id"]])
    selected = {}
    while pending:
        key = pending.popleft()
        if key in selected:
            continue
        task = graph[key]
        if (
            task.status is not TaskStatus.COMPLETED
            or task.review_required
            or not task.delivery
            or task.delivery.workspace_id != workspace
            or any(
                not matches_result(edge, graph.get(edge.producer_id))
                for edge in task.dependencies
            )
        ):
            raise ValueError("请先确认交付及所有上游版本均已通过验收。")
        item = _item(task)
        selected[key] = item
        pending.extend(item["dependencies"])
    dependents = [
        _reference(graph[key])
        for key in affected_tasks(graph, list(selected))
        if key not in selected and graph[key].delivery
    ]
    return {
        "target": target,
        "workspace_id": identity,
        "items": list(selected.values()),
        "dependents": dependents,
    }


def binding(ticket: str, task_id: str) -> str:
    """确定性的提交标记，用来识别同一份失效观察在中断前完成的修改。"""
    return hashlib.sha256(f"{ticket}:{task_id}".encode()).hexdigest()[:32]


def authorized(scope: dict, graph: dict[str, Task], observation: dict) -> bool:
    """在任务锁内校验本次获准的完整图和修订。禁止把新引用纳入旧授权。"""
    changed = observation["changed"]
    ticket = observation["ticket"]
    selected = {node["task_id"] for node in scope["items"]}
    if not changed or not ticket or not set(changed) <= selected:
        return False
    target = scope["target"]
    if any(scope["items"][0].get(k) != v for k, v in target.items()):
        return False
    nodes = [*scope["items"], *scope["dependents"]]
    if set(affected_tasks(graph, list(selected))) != {n["task_id"] for n in nodes}:
        return False
    affected = set(affected_tasks(graph, changed))
    if set(observation["affected"]) != affected:
        return False
    reopened = set()
    committed = []
    for node in nodes:
        key = node["task_id"]
        task = graph.get(key)
        if (
            not task
            or not task.delivery
            or task.status in (TaskStatus.CANCELLED, TaskStatus.FAILED)
        ):
            return False
        current = _reference(task)
        if (
            key in affected
            and task.review_required
            and task.revision == node["expected_revision"] + 1
            and task.verified_run_id is None
            and task.verified_version is None
            and task.verified_artifact_id is None
        ):
            current["expected_revision"] -= 1
            current.pop("generation")
            reopened.add(key)
            if task.delivery.binding == binding(ticket, key):
                committed.append(key)
        elif key in selected:
            if task.status is not TaskStatus.COMPLETED or task.review_required:
                return False
            if _item(task) != node or any(
                edge.revoked or edge.producer_id not in selected
                for edge in task.dependencies
            ):
                return False
        if any(node.get(k) != v for k, v in current.items()):
            return False
    # 崩溃后 initialize 可沿已提交的版本向下游补写，修订号仍然只能增加一次。
    return reopened <= set(affected_tasks(graph, committed))


def observation(status: str, graph: dict[str, Task], changed: list[str]) -> dict:
    reasons = {
        "satisfied": "本次核对的交付版本与上游引用均匹配。",
        "unsatisfied": "交付或输入版本已变化，请复核关联任务。",
        "unknown": "暂时无法核实交付版本，请稍后重试。",
        "revoked": "任务版本或引用授权已失效，已停止复核。",
    }
    result = {
        "status": status,
        "reason": reasons[status],
        "observed_at": datetime.now(UTC).isoformat(),
        "changed": changed,
        "affected": affected_tasks(graph, changed),
    }
    if changed:
        result["ticket"] = uuid4().hex
    return result
