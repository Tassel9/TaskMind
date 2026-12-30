"""桌面专属持续授权、同一读快照与重新连接。"""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from tests.offline.server.test_agent_server import _require_result, _rpc_call
from tests.offline.server.test_agent_server import make_app as make_app
from tests.offline.server.test_mandate_integration import HEADERS


def test_goal_rpc_requires_desktop_confirmation_and_restores_history(
    make_app, tmp_path
):
    app, host, model = make_app()
    host.connectors.root = tmp_path
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    now = datetime.now(UTC)

    def at(minutes):
        return (now + timedelta(minutes=minutes)).isoformat()

    def call(ws, method, **params):
        response, events = _rpc_call(ws, 1, method, params)
        assert not events
        return _require_result(response)

    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        with client.websocket_connect("/rpc") as ws:
            for method in ("mandate.createGoal", "mandate.goals", "mandate.updateGoal"):
                response, _ = _rpc_call(ws, 1, method)
                assert "桌面" in response["error"]["message"]
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:
            host.mandates.store.clock = lambda: now
            cid = call(ws, "connections.start", provider="workspace", confirmed=True)
            gid = call(
                ws,
                "grants.create",
                **cid,
                confirmed=True,
                path="private.csv",
                background=True,
                expires_at=at(60),
            )
            request = dict(
                **gid,
                confirmed=True,
                label="检查，周报",
                timezone="Asia/Shanghai",
                budget=dict(priority=2, checks=3, notifications=1),
                windows=[dict(due_at=at(m), until=at(m + 5)) for m in (5, 15)],
            )
            for patch in (
                {"confirmed": False},
                {"confirmed": 1},
                {"windows": [request["windows"][0]]},
                {"label": "private@example.test"},
                {"windows": [*request["windows"], {"due_at": at(21), "until": at(65)}]},
                {"windows": [dict(due_at=at(1), until=at(8)), *request["windows"]]},
                {"budget": {"checks": True}},
                {"target": {"path": "extra.csv"}},
            ):
                response, _ = _rpc_call(ws, 1, "mandate.createGoal", request | patch)
                assert "error" in response and "private" not in str(response)
            assert not call(ws, "mandate.list")["mandates"]
            goal = call(ws, "mandate.createGoal", **request)["goal"]
            assert "private" not in str(goal)
            snapshot = call(ws, "mandate.list")
            assert snapshot["goals"] == [goal]
            assert goal["checks"] == snapshot["mandates"]
            assert snapshot["budget"]["used"]["model_calls"] == 0
            now += timedelta(minutes=6)
            client.portal.call(host.mandates.scan)
            (notice,) = call(ws, "mandate.pull")["notifications"]
            assert "private" not in str(notice)
        assert not model.requests

    app, host, model = make_app()
    host.connectors.root = tmp_path
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10023)) as client:
        host.mandates.store.clock = lambda: now
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:
            (restored,) = call(ws, "mandate.goals")["goals"]
            assert restored["state"] == "active" and restored["id"] == goal["id"]
            assert restored["history"][0]["status"] == "unsatisfied"
            action = dict(action="handled", goal_id=goal["id"])
            assert "error" in _rpc_call(ws, 1, "mandate.updateGoal", action)[0]
            finished = call(ws, "mandate.updateGoal", **action, confirmed=True)["goal"]
            assert finished["state"] == "finished"
            assert finished["stop_reason"] == "handled"
            assert finished["checks"][0]["delivery"] == "unknown"
            assert finished["checks"][1]["stop_reason"] == "handled"
            now += timedelta(minutes=10)
            client.portal.call(host.mandates.scan)
            assert not call(ws, "mandate.pull")["notifications"]
            assert call(ws, "mandate.goals")["goals"] == [finished]
            assert not model.requests
