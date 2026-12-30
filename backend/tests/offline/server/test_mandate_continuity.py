"""Desktop RPC, two hosts, one regular reminder and one urgent reserve."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.mandate import resources
from tests.offline.server.test_agent_server import _require_result, _rpc_call
from tests.offline.server.test_agent_server import make_app as make_app
from tests.offline.server.test_mandate_integration import HEADERS


def test_priority_recheck_after_restart_and_silent_goals(
    make_app, tmp_path, monkeypatch
):
    monkeypatch.setitem(resources.DAILY, "notifications", 2)
    monkeypatch.setitem(resources.RESERVED, "notifications", 1)
    base = (datetime.now(UTC) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    now = base

    def at(minutes):
        return (base + timedelta(minutes=minutes)).isoformat()

    @contextmanager
    def desktop():
        app, host, model = make_app()
        host.connectors.root = tmp_path
        app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
        with TestClient(app, client=("127.0.0.1", 10023)) as client:
            host.mandates.store.clock = lambda: now
            with client.websocket_connect("/rpc", headers=HEADERS) as ws:

                def call(method, **params):
                    response, events = _rpc_call(ws, 1, method, params)
                    assert not events
                    return _require_result(response)

                yield call, lambda: client.portal.call(host.mandates.scan)
        assert not model.requests

    windows = [dict(due_at=at(m), until=at(m + 5)) for m in (5, 20, 30)]
    with desktop() as (call, scan):
        conn = call("connections.start", provider="workspace", confirmed=True)

        def approve(filename):
            return call(
                "grants.create",
                **conn,
                confirmed=True,
                path=filename,
                background=True,
                expires_at=at(120),
            )

        def create(label, notifications):
            return call(
                "mandate.createGoal",
                **approve(label + ".csv"),
                label=label,
                confirmed=True,
                timezone="UTC",
                windows=windows,
                budget=dict(
                    priority=0, checks=3, rechecks=1, notifications=notifications
                ),
            )["goal"]

        low = create("low", 1)
        quiet = create("quiet", 0)
        high = call(
            "mandate.create",
            **approve("high.csv"),
            confirmed=True,
            schedule=dict(timezone="UTC", **windows[0]),
            budget={"priority": 2},
        )["mandate"]
        now = base + timedelta(minutes=6)
        scan()
        (first,) = call("mandate.pull")["notifications"]
        assert first["mandate_id"] == high["id"]
        assert not call("mandate.pull")["notifications"]
        state = call("mandate.list")
        assert state["budget"]["used"] == dict(
            checks=3, notifications=1, rechecks=0, model_calls=0
        )
        by_id = {g["id"]: g for g in state["goals"]}
        assert by_id[low["id"]]["budget"]["blocked"] == "shared_notifications"
        assert by_id[quiet["id"]]["state"] == "active"
        assert by_id[quiet["id"]]["checks"][0]["stop_reason"] == "budget_exhausted"

    # A new host sees the same limits, used slots and pending reminders.
    with desktop() as (call, scan):
        assert not call("mandate.pull")["notifications"]
        now = base + timedelta(minutes=9, seconds=30)
        (second,) = call("mandate.pull")["notifications"]
        assert second["mandate_id"] == low["checks"][0]["id"]
        for _ in range(2):
            call("mandate.ack", notification_id=second["notification_id"])
        assert not call("mandate.pull")["notifications"]
        for name in ("quiet.csv", "low.csv"):
            (tmp_path / name).write_bytes(b"ready")
        now = base + timedelta(minutes=21)
        scan()
        now = base + timedelta(minutes=31)
        scan()
        state = call("mandate.list")
        assert state["budget"]["used"] == dict(
            checks=5, notifications=2, rechecks=1, model_calls=0
        )
        assert len(state["goals"]) == 2
        for goal in state["goals"]:
            assert goal["stop_reason"] == "satisfied"
            assert goal["checks"][2]["stop_reason"] == "goal_satisfied"
            assert goal["checks"][2]["observed_at"] is None
            assert goal["history"][-1]["status"] == "satisfied"
            assert goal["budget"]["used"]["checks"] == 2
            expected = int(goal["id"] == low["id"])
            assert goal["budget"]["used"]["notifications"] == expected
            assert goal["budget"]["used"]["rechecks"] == expected
        assert not call("mandate.pull")["notifications"]
        now += timedelta(days=1)
        tomorrow = call("mandate.list")
        assert not any(tomorrow["budget"]["used"].values())
        assert tomorrow["goals"] == state["goals"]
