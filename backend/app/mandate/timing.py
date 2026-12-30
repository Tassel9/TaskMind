"""手动关联评审的时点。每次改约保存输入和倒推结果，固定约定独立保留。"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.connectors.store import ConnectorError

Minutes = Annotated[int, Field(strict=True, ge=0, le=60 * 24 * 30)]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    role: Literal["owner", "attendee"]
    review_at: AwareDatetime
    review_minutes: Minutes
    draft_minutes: Minutes
    request_cutoff: AwareDatetime | None = None
    request_minutes: Minutes = 0
    notice_minutes: Minutes = 15

    def calculate(self) -> tuple[datetime | None, dict]:
        """按经过时间计算，避免跨夏令时时直接减本地时钟。"""
        timing = self.model_dump(mode="json")
        if self.role == "attendee":
            return None, timing
        if self.request_cutoff is None and self.request_minutes:
            raise ConnectorError("请填写加急截止时间。")
        try:
            source = self.review_at.astimezone(UTC) - timedelta(
                minutes=self.review_minutes + self.draft_minutes
            )
            decision = source
            if self.request_cutoff is not None:
                decision = min(
                    source,
                    self.request_cutoff.astimezone(UTC)
                    - timedelta(minutes=self.request_minutes),
                )
            due = decision - timedelta(minutes=self.notice_minutes)
        except OverflowError:
            raise ConnectorError("评审时间超出可用范围。") from None
        timing.update(source_due=source.isoformat(), decision_at=decision.isoformat())
        return due, timing
