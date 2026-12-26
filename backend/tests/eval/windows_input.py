"""Windows 本地 UIA 验证。运行 python -m tests.eval.windows_input。

使用自建、隐藏、不可激活的两扇窗口。直接以子 HWND 创建 UIA 元素，避免枚举用户窗口。
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading

from app.computer.win_helper.handlers import handle_type_text
from app.computer.win_helper.state import SessionState
from app.computer.win_helper.uia_tree import _build_element_info, read_runtime_id


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("Windows UI Automation required")
    import uiautomation as auto
    import win32con as c
    import win32gui as win

    ready: queue.Queue = queue.Queue()
    stop = threading.Event()

    def controls() -> None:
        parents = []
        try:
            for _ in range(2):
                parents.append(
                    win.CreateWindowEx(
                        0x08000000 | c.WS_EX_TOOLWINDOW,
                        "STATIC",
                        "TaskMind",
                        c.WS_POPUP,
                        -26000,
                        -26000,
                        220,
                        125,
                        0,
                        0,
                        0,
                        None,
                    )
                )
            fields = [
                win.CreateWindowEx(
                    0,
                    "EDIT",
                    "111",
                    c.WS_CHILD | c.WS_VISIBLE | flags,
                    0,
                    30 * n,
                    150,
                    25,
                    parents[0],
                    n + 1,
                    0,
                    None,
                )
                for n, flags in enumerate((0, 0, c.ES_PASSWORD))
            ]
            ready.put((*parents, *fields))
            while not stop.wait(0.002):
                win.PumpWaitingMessages()
        finally:
            for hwnd in parents:
                win.DestroyWindow(hwnd)

    worker = threading.Thread(target=controls, daemon=True)
    worker.start()
    try:
        first, second, order, other, password = ready.get(timeout=5)
        state = SessionState()
        state.begin_session("fixture")
        state.set_target(os.getpid(), None, "fixture")

        def bind(hwnd: int) -> None:
            control = auto.ControlFromHandle(hwnd)
            field = _build_element_info(
                control,
                "e2",
                runtime_id=read_runtime_id(control),
                force_focused=False,
                allow_reported_focus=False,
            )
            assert field is not None
            if hwnd == password:
                assert field.value is None and field.title is None
            state.attach_observation(
                observation_id="fixture-observation",
                elements={"e2": field},
                windows={"w1": first},
                screenshot_mapping=None,
                target_pid=os.getpid(),
                focused_window=first,
                focused_window_bounds=None,
                focused_element_ref=None,
            )

        def check(mode: str, text: str) -> str:
            result = handle_type_text(
                state,
                {
                    "session_id": "fixture",
                    "expected_observation_id": "fixture-observation",
                    "element_ref": "e2",
                    "text": text,
                    "mode": mode,
                },
            )
            assert not win.IsWindowVisible(first) and not win.IsWindowVisible(second)
            return f"{result['method']}/{result['verification_status']}"

        bind(order)
        win.SetWindowPos(order, 0, 0, 30, 150, 25, c.SWP_NOACTIVATE)
        win.SetWindowPos(other, 0, 0, 0, 150, 25, c.SWP_NOACTIVATE)
        records = {"reordered": check("replace", "465")}
        assert win.GetWindowText(order) == "465" and win.GetWindowText(other) == "111"
        bind(order)
        records["already_matched"] = check("replace", "465")
        bind(order)
        records["append"] = check("append", "0")
        assert win.GetWindowText(order) == "4650"
        bind(password)
        records["protected"] = check("replace", "655")
        bind(order)
        win.SetParent(order, second)
        records["different_window"] = check("replace", "900")
        assert win.GetWindowText(order) == "4650"
        assert records == {
            "reordered": "uia_set_value/verified",
            "already_matched": "already_matched/verified",
            "append": "uia_set_value/verified",
            "protected": "none/unverified",
            "different_window": "none/unverified",
        }, records
        print(json.dumps(records, indent=2))
    finally:
        stop.set()
        worker.join(timeout=5)
        assert not worker.is_alive()


if __name__ == "__main__":
    main()
