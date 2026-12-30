"""Run python -m tests.eval.windows_receipt_check on a hosted Windows runner.

Own HWNDs only. The GUI thread pumps real EDIT notifications while the caller
uses UI Automation. No global input, desktop enumeration, or screen capture.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import queue
import secrets
import sys
import threading
from concurrent.futures import Future
from ctypes import wintypes

from app.agent.input_verification import ComputerInputChecks
from app.computer.helper_runtime import ComputerHelperRuntime
from app.computer.models import Element, Observation
from app.computer.win_helper.handlers import handle_type_text
from app.computer.win_helper.state import SessionState
from app.computer.win_helper.uia_tree import _build_element_info, read_runtime_id
from app.models.types import ToolCall, ToolResult


class LocalTransport:
    """Dispatch in process so the observation is limited to fixture HWNDs."""

    def __init__(self):
        self.state = SessionState()
        self.receipts = []

    async def call(self, method, params):
        assert method == "type_text" and params["mode"] == "replace"
        receipt = handle_type_text(self.state, params)
        self.receipts.append(receipt)
        return receipt


def record(checks, name, result, **args):
    checks.record(
        ToolCall(id=name, name=name, arguments=args),
        ToolResult(
            tool_call_id=name,
            tool_name=name,
            success=True,
            output=result.model_dump_json(),
            duration_ms=0,
        ),
    )


def main():
    if not (
        __debug__
        and sys.platform == "win32"
        and os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv("FIXTURE_RUNNER_KIND") == "github-hosted"
    ):
        raise SystemExit("Requires GitHub-hosted Windows with assertions enabled")
    import uiautomation as auto
    import win32con as c
    import win32gui as win

    user = ctypes.windll.user32
    for fn in (user.GetActiveWindow, user.GetForegroundWindow, user.GetFocus):
        fn.restype = wintypes.HWND
    for fn in (user.SetActiveWindow, user.SetFocus):
        fn.argtypes = [wintypes.HWND]
        fn.restype = wintypes.HWND
    commands = queue.Queue()
    stop = threading.Event()
    parents, writes, confirmed = [], {}, {}
    initial, desired = secrets.token_hex(6), secrets.token_hex(8)
    destroy = c.WM_APP + 10
    retire = set()

    def proc(hwnd, msg, wp, lp):
        if msg == c.WM_COMMAND and wp >> 16 == c.EN_CHANGE and lp in writes:
            writes[lp] += 1
            confirmed[lp] = win.GetWindowText(lp) == desired
            if lp in retire:
                # Release WM_SETTEXT before destruction. UIA's SetValue waits
                # after the native call, before the helper tries to read back.
                win.PostMessage(hwnd, destroy, 0, lp)
            return 0
        if msg == destroy and lp in retire and hwnd in parents:
            retire.remove(lp)
            win.DestroyWindow(lp)
            return 0
        return win.DefWindowProc(hwnd, msg, wp, lp)

    def pump():
        while not stop.wait(0.001):
            win.PumpWaitingMessages()
            try:
                op, result = commands.get_nowait()
            except queue.Empty:
                continue
            try:
                result.set_result(op())
            except Exception as exc:
                result.set_exception(exc)

    def gui(op):
        result = Future()
        commands.put((op, result))
        return result.result(timeout=10)

    def create():
        wc = win.WNDCLASS()
        wc.hInstance = win.GetModuleHandle(None)
        wc.lpszClassName = "TaskMindReceiptFixture"
        wc.lpfnWndProc = proc
        win.RegisterClass(wc)
        for x in (20, 360):
            parents.append(
                win.CreateWindowEx(
                    0,
                    wc.lpszClassName,
                    "TaskMind fixture",
                    c.WS_OVERLAPPEDWINDOW | c.WS_VISIBLE,
                    x,
                    30,
                    300,
                    145,
                    0,
                    0,
                    wc.hInstance,
                    None,
                )
            )

    def edit(parent):
        hwnd = win.CreateWindowEx(
            0,
            "EDIT",
            initial,
            c.WS_CHILD | c.WS_VISIBLE,
            12,
            12,
            240,
            30,
            parent,
            1,
            0,
            None,
        )
        writes[hwnd] = 0
        confirmed[hwnd] = False
        return hwnd

    def focus(parent, field):
        user.SetActiveWindow(parent)
        user.SetFocus(field)
        assert user.GetActiveWindow() == parent and user.GetFocus() == field
        return user.GetForegroundWindow() == parent

    def run(case):
        a, b = parents
        target, peer = gui(lambda: (edit(a), edit(b)))
        handles = {"original": target, "peer": peer}
        fg_before = gui(lambda: focus(a, target))
        controls, ids = {}, {}

        def identify(name, parent):
            hwnd = handles[name]
            ctrl = controls[name] = auto.ControlFromHandle(hwnd)
            assert ctrl.ProcessId == os.getpid() and ctrl.NativeWindowHandle == hwnd
            assert ctrl.GetTopLevelControl().NativeWindowHandle == parent
            rid = read_runtime_id(ctrl)
            assert rid and rid not in ids.values()
            ids[name] = rid

        identify("original", a)
        identify("peer", b)
        field = _build_element_info(
            controls["original"],
            "e2",
            runtime_id=ids["original"],
            force_focused=False,
            allow_reported_focus=True,
        )
        assert field and field.editable and field.value == initial
        transport = LocalTransport()
        runtime = ComputerHelperRuntime(transport)
        session = runtime.begin_session(case)
        snap = Observation(
            elements=(Element(**field.to_json()),), focused_element_ref="e2"
        )
        session.attach_snapshot(snap)
        state = transport.state
        state.begin_session(session.session_id)
        state.set_target(os.getpid(), None, "fixture")
        state.attach_observation(
            observation_id=snap.id,
            elements={"e2": field},
            windows={"w1": a},
            screenshot_mapping=None,
            target_pid=os.getpid(),
            focused_window=a,
            focused_window_bounds=None,
            focused_element_ref="e2",
        )
        checks = ComputerInputChecks()
        record(checks, "computer_observe", snap)
        fg_after = fg_before
        if case == "focus_switch":
            fg_after = gui(lambda: focus(b, peer))
            assert gui(lambda: user.GetActiveWindow() == b and user.GetFocus() == peer)
        if case == "replace_control":
            rect = win.GetWindowRect(target)
            gui(lambda: win.DestroyWindow(target))
            handles["replacement"] = gui(lambda: edit(a))
            identify("replacement", a)
            assert win.GetWindowRect(handles["replacement"]) == rect
        if case == "destroy_after_write":
            gui(lambda: retire.add(target))

        action = asyncio.run(runtime.type(desired, "e2", mode="replace"))
        record(checks, "computer_type", action, element_ref="e2", mode="replace")
        assert len(transport.receipts) == 1
        receipt = transport.receipts[0]
        verified = case in ("success", "focus_switch")
        written = case != "replace_control"
        report = {}
        for name, hwnd in handles.items():
            alive = bool(win.IsWindow(hwnd))
            same = alive and read_runtime_id(controls[name]) == ids[name]
            report[name] = dict(
                window="B" if name == "peer" else "A",
                identity=list(ids).index(name) + 1,
                same_identity=same,
                writes=writes[hwnd],
                observed_requested_value=confirmed[hwnd],
            )
            if alive:
                assert same
                expected = desired if name == "original" and written else initial
                assert win.GetWindowText(hwnd) == expected
        print(
            json.dumps(
                dict(
                    case=case,
                    controls=report,
                    foreground_at_observation=fg_before,
                    foreground_at_action=fg_after,
                    receipt=receipt,
                    runtime=action.verification_status.value,
                    final=checks.status.value,
                )
            ),
            flush=True,
        )
        for name, item in report.items():
            expected_write = name == "original" and written
            assert item["writes"] == int(expected_write)
            assert item["observed_requested_value"] == expected_write
            assert item["same_identity"] == (name != "original" or verified)
        assert receipt["element_ref"] == "e2"
        assert receipt["method"] == ("uia_set_value" if written else "none")
        assert receipt["delivery_status"] == (
            "delivered" if written else "not_applicable"
        )
        assert receipt["verification_status"] == (
            "verified" if verified else "unverified"
        )
        assert receipt["evidence"] == dict(
            mode="replace",
            same_target=verified,
            value_matches=True if verified else None,
        )
        assert action.verification_status.value == receipt["verification_status"]
        assert checks.status.value == ("satisfied" if verified else "unknown")
        assert checks.blocked != verified
        if case == "destroy_after_write":
            assert checks.needs_observation and not win.IsWindow(target)
        for hwnd in handles.values():
            if win.IsWindow(hwnd):
                gui(lambda h=hwnd: win.DestroyWindow(h))

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    try:
        gui(create)
        for case in (
            "success",
            "focus_switch",
            "replace_control",
            "destroy_after_write",
        ):
            run(case)
    finally:
        try:
            for hwnd in parents:
                gui(lambda h=hwnd: win.DestroyWindow(h))
        finally:
            stop.set()
            thread.join(timeout=5)
            assert not thread.is_alive()


if __name__ == "__main__":
    main()
