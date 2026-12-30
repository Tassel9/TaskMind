"""跨运行、任务和事件共享的数据。用户要求与模型可写的 TaskPatch 分离。"""

from __future__ import annotations

import hashlib
import os
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def workspace_id(root: str | Path) -> str:
    return hashlib.sha256(
        os.path.normcase(str(Path(root).resolve())).encode()
    ).hexdigest()


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _WorkspaceFile(_Frozen):
    path: str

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


class CsvSum(_WorkspaceFile):
    """授权读取的输入和计算规则。只向模型公开格式，不提供答案。"""

    column: str = Field(min_length=1, max_length=128)
    format: Literal["合计=整数"] = "合计=整数"

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if PureWindowsPath(self.path).suffix.lower() != ".csv" or any(
            part.casefold() in {".ssh", ".aws", ".venv"}
            for part in PureWindowsPath(self.path).parts
        ):
            raise ValueError("expected a CSV input in the workspace")
        if self.column != self.column.strip() or not self.column.isprintable():
            raise ValueError("invalid CSV column")
        return self


class DeliveryRequirement(_WorkspaceFile):
    """仅由宿主提供。exact_content 是公开给模型的 UTF-8 文本，逐字节核对。"""

    create: bool = False
    require_write: bool = False
    publish: bool | None = None  # None 不指定，False 明确无需发布
    match_final: bool = True
    exact_content: str | None = Field(default=None, max_length=100_000)
    content_uncertain: bool = False
    csv_sum: CsvSum | None = None

    @model_validator(mode="after")
    def check_business_rule(self) -> Self:
        if self.csv_sum is not None and (
            self.exact_content is not None
            or PureWindowsPath(self.csv_sum.path) == PureWindowsPath(self.path)
        ):
            raise ValueError("conflicting constraints for CSV input or report")
        return self


class FrozenDelivery(_Frozen):
    """首个请求时的初态，恢复和 Task 更新只复用该版本。"""

    version: Literal[1] = 1
    root_run_id: str
    workspace_id: str | None
    requirement: DeliveryRequirement
    initial: Literal["missing", "present", "unknown"]
    initial_version: str | None = None
    input_version: str | None = None
    # 宿主修改要求、授权或撤销后换代。恢复旧检查点也不能复用新授权。
    binding: str | None = Field(default=None, exclude_if=lambda v: v is None)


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
