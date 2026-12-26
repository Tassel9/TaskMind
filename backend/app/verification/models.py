"""跨运行、任务和事件共享的数据。用户要求与模型可写的 TaskPatch 分离。"""

from __future__ import annotations

import hashlib
import os
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def workspace_id(root: str | Path) -> str:
    return hashlib.sha256(
        os.path.normcase(str(Path(root).resolve())).encode()
    ).hexdigest()


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DeliveryRequirement(_Frozen):
    """仅由宿主提供。exact_content 是公开给模型的 UTF-8 文本，逐字节核对。"""

    path: str
    create: bool = False
    require_write: bool = False
    publish: bool | None = None  # None 不指定，False 明确无需发布
    match_final: bool = True
    exact_content: str | None = Field(default=None, max_length=100_000)
    content_uncertain: bool = False

    @field_validator("path")
    @classmethod
    def workspace_relative(cls, value: str) -> str:
        path = PureWindowsPath(value)
        if (
            path.anchor
            or not path.parts
            or any(c in value for c in '<>:"|?*')
            or any(ord(c) < 32 for c in value)
            or any(
                p.endswith((".", " "))
                or p.casefold() in {".env", ".git", ".taskmind"}
                or p.casefold().startswith(".env.")
                or p.split(".")[0].upper()
                in {
                    "CON",
                    "NUL",
                    "AUX",
                    "PRN",
                    *(f"COM{i}" for i in range(1, 10)),
                    *(f"LPT{i}" for i in range(1, 10)),
                }
                for p in path.parts
            )
        ):
            raise ValueError("expected a safe workspace-relative file path")
        return path.as_posix()


class FrozenDelivery(_Frozen):
    """首个请求时的初态，恢复和 Task 更新只复用该版本。"""

    version: Literal[1] = 1
    root_run_id: str
    workspace_id: str | None
    requirement: DeliveryRequirement
    initial: Literal["missing", "present", "unknown"]
    initial_version: str | None = None


class VerificationStatus(StrEnum):
    SATISFIED = "satisfied"
    UNSATISFIED = "unsatisfied"
    UNKNOWN = "unknown"


class VerificationCheck(_Frozen):
    name: str
    status: VerificationStatus
    detail: str


class TaskDecision(_Frozen):
    task_id: str
    revision: int
    status: VerificationStatus
    enforced: bool
    file_version: str | None = None
    artifact_id: str | None = None


class VerificationReport(_Frozen):
    """给客户端的事实性结果。不暴露内容、绝对路径或模型草稿。"""

    status: VerificationStatus
    path: str
    checks: tuple[VerificationCheck, ...]
    artifact_id: str | None = None
    extra_artifact_ids: tuple[str, ...] = ()
    file_version: str | None = None
    sha256: str | None = None
    operation_ids: tuple[str, ...] = ()
    task_decisions: tuple[TaskDecision, ...] = ()
    invalidated_task_ids: tuple[str, ...] = ()
    draft_sha256: str | None = None
    reporting: Literal["observed", "verified", "honest_failure", "plan"] = "verified"

    @property
    def learnable(self) -> bool:
        return (
            self.status is VerificationStatus.SATISFIED
            and self.reporting == "verified"
            and not self.extra_artifact_ids
            and not self.invalidated_task_ids
        )
