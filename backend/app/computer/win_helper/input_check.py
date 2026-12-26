"""仅在 type_text 调用内持有原始控件，按本次授权的输入语义核对回读。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import windows_api
from .state import SESSION_OK, SessionState
from .uia_tree import ElementInfo, read_runtime_id


@dataclass(frozen=True, slots=True, repr=False)
class InputTarget:
    session_id: str
    pid: int
    hwnd: int
    info: ElementInfo

    def same_control(self, state: SessionState) -> bool:
        """UIA 绑定的原控件须仍是同一进程、窗口、RuntimeId 下的非敏感控件。"""
        control = self.info.control
        try:
            return bool(
                self.info.runtime_id
                and state.check_session(self.session_id) == SESSION_OK
                and state.target_pid == self.pid == control.ProcessId
                and windows_api.is_window(self.hwnd)
                and windows_api.get_window_pid(self.hwnd) == self.pid
                and control.GetTopLevelControl().NativeWindowHandle == self.hwnd
                and read_runtime_id(control) == self.info.runtime_id
                and control.IsPassword is False
            )
        except Exception:  # UIA 可能在任意一次跨进程调用时失效
            return False

    def read(self, state: SessionState) -> str | None:
        """读取当前完整值，观察中的 value 可能被截断，不能用作回读结果。"""
        if not self.same_control(state):
            return None
        try:
            value = self.info.control.GetValuePattern().Value
        except Exception:
            return None
        return value if isinstance(value, str) and self.same_control(state) else None

    def set_value(self, state: SessionState, before: str, expected: str) -> str:
        """一次定向写入。调用失败也可能已经生效，禁止再发键盘事件。"""
        try:
            pattern = self.info.control.GetValuePattern()
            if pattern.IsReadOnly is not False or self.read(state) != before:
                return "not_applicable"
            posted = pattern.SetValue(expected)
            return "delivered" if posted else "failed"
        except Exception:
            return "failed"

    def receipt(
        self,
        state: SessionState,
        *,
        expected: str | None,
        mode: str,
        method: str = "none",
        execution_mode: str = "background",
        delivery: str = "not_applicable",
        characters: int = 0,
    ) -> dict[str, Any]:
        """回执只写核对结论。失去身份时连字段值也不读取。"""
        actual = self.read(state) if expected is not None else None
        matches = actual == expected if actual is not None else None
        status = (
            "unverified" if matches is None else "verified" if matches else "mismatch"
        )
        return {
            "characters": characters,
            "element_ref": self.info.ref,
            "delivery_status": delivery,
            "verification_status": status,
            "evidence": {
                "mode": mode,
                "same_target": actual is not None,
                "value_matches": matches,
            },
            "method": method,
            "execution_mode": execution_mode,
        }
