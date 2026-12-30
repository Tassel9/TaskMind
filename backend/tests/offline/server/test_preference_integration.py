"""Authenticated desktop -> host -> v5 turn -> actual runtime, without a network."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.memory import profile
from app.memory.preferences import store
from app.models.types import ToolCall
from tests.offline.memory.test_p2_feedback import FRAME, MATCH, PICK, REQUEST, USE
from tests.offline.memory.test_preference_store import TokenCipher
from tests.offline.server.test_agent_server import (
    _model_response,
    _require_result,
    _rpc_call,
    make_app,  # noqa: F401
)

HEADERS = {"origin": "null", "X-TaskMind-Desktop": "p" * 64}
HARD = "甲和乙每个分别20元和30元，两件有优惠，预算最多45元。选哪个？只回一个原名。"


def test_literal_choices_across_chats_and_single_withdrawal(desktop):
    call, change, send = desktop
    change("enable")
    frame = dict(audience="self", object="画册", purpose="", conditions=[])
    query = (
        "我自用的画册，封面图案有条纹和圆点，其他条件相同。"
        "请按这个顺序分两行列出来供我选，每行只写选项名。"
    )
    shown = []
    for turn, choice in enumerate(["就选圆点吧。", "第一个。", "我选圆点。"]):
        request = query.replace("条纹和圆点", "圆点和条纹") if turn == 1 else query
        reply = "圆点\n条纹" if turn == 1 else "条纹\n圆点"
        # Local transcription consumes no model response.
        first = call(
            "conversation.send",
            conversation_id=call("conversation.create")["conversation"]["id"],
            input_id=uuid4().hex,
            content=request,
        )
        assert first["content"] == reply and first["preference_result_id"]
        shown.append(first["conversation_id"])
        send(choice, "好的。", frame, reply=first)
        (item,) = call("preference.list")["items"]
        assert item["choices"] == turn + 1
    assert item["state"] == "active" and item["value"] == "圆点"
    assert "choice_set" not in item
    delegated = (
        "我自用的画册，封面图案有圆点和条纹，其他条件相同。请帮我选一种，只回选项名。"
    )
    assert len(send(delegated, "条纹")[1]) == 1
    state = change("auto_on")
    _, calls = send(delegated, "圆点", USE)
    assert len(calls) == 2 and not calls[-1].tools
    assert any(m.name == "taskmind_preference" for m in calls[-1].messages)
    changed = delegated.replace("条纹", "方格")
    _, calls = send(changed, "方格", USE, dict(audience="self", mode="skip", checks=[]))
    assert len(calls) == 3
    assert not any(m.name == "taskmind_preference" for m in calls[-1].messages)
    assert len(send(delegated, "条纹", skip_preference_once=True)[1]) == 1
    send("这次我自己用的画册要条纹。", "条纹")
    send("给我朋友选个画册封面，条纹和圆点都能用。", "条纹")
    assert call("preference.list") == state
    params = {"item_id": item["id"], "expected_revision": state["revision"]}
    records = call("preference.evidence", **params)
    assert [row["selected"] for row in records["events"]] == [2, 1, 2]
    assert "choice_set" not in str(records)
    result = call("preference.change", action="withdraw", evidence_position=2, **params)
    assert result["items"][0]["state"] == "observing"
    assert result["items"][0]["support"] == 2
    assert len(send(delegated, "条纹")[1]) == 1
    assert call("conversation.get", conversation_id=shown[1])["messages"]
    call("conversation.delete", conversation_id=shown[1])
    assert call("preference.list")["items"][0]["support"] == 2
    call("conversation.delete", conversation_id=shown[0])
    assert call("preference.list")["items"][0]["support"] == 1


@pytest.fixture
def desktop(make_app, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(store, "_WindowsDPAPI", TokenCipher)
    monkeypatch.setattr(profile, "_WindowsDPAPI", TokenCipher)
    app, host, adapter = make_app(responses=[])
    host.workspace_root = host.connectors.root = tmp_path
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        assert host.preference_store.v5 and host.preferences.p2 and host.preferences.p3
        assert host.preferences.execution == "e2"
        assert host.conversation_service.decision_policy == "d4"
        assert not host.preferences.trial and not host.preferences.shadow_enabled
        with client.websocket_connect("/rpc") as ws:
            assert "error" in _rpc_call(ws, 1, "preference.list")[0]
            assert (
                "error"
                in _rpc_call(
                    ws,
                    2,
                    "preference.change",
                    dict(action="enable", expected_revision=0),
                )[0]
            )
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:

            def call(method, **params):
                return _require_result(_rpc_call(ws, 1, method, params)[0])

            def change(action, item=None):
                state = call("preference.list")
                args = {"action": action, "expected_revision": state["revision"]}
                if item:
                    args["item_id"] = item
                return call("preference.change", **args)

            def send(text, answer, *classifications, reply=None, tool=None, **kwargs):
                params = {"input_id": uuid4().hex, "content": text, **kwargs}
                if reply:
                    params["conversation_id"] = reply["conversation_id"]
                    params["reply_to_result_id"] = reply["preference_result_id"]
                else:
                    params["conversation_id"] = call("conversation.create")[
                        "conversation"
                    ]["id"]
                start = len(adapter.requests)
                adapter.responses.extend(
                    _model_response(json.dumps(c, ensure_ascii=False))
                    for c in classifications
                )
                if tool:
                    adapter.responses.append(_model_response("", (tool,)))
                adapter.responses.append(_model_response(answer))
                result = call("conversation.send", **params)
                assert result["content"] == answer
                assert not adapter.responses
                return result, adapter.requests[start:]

            yield call, change, send


def test_off_and_skipped_turns_bypass_all_preference_dispatch(desktop):
    call, change, send = desktop
    initial = call("preference.list")
    assert not initial["enabled"] and not initial["auto_apply"] and not initial["items"]
    for state, options in (
        ("off", {}),
        ("enabled", dict(skip_preference_once=True)),
        ("disabled", {}),
    ):
        if state == "enabled":
            change("enable")
        if state == "disabled":
            change("disable")
        result, requests = send(HARD, "甲", **options)
        assert len(requests) == 1 and requests[0].tools
        assert not result.get("preference_result_id")
        assert not call(
            "conversation.get", conversation_id=result["conversation_id"]
        ).get("preference_result_id")
        assert not call("preference.list")["items"]


def test_actual_host_learns_only_from_corrections_and_rechecks_consent(desktop):
    call, change, send = desktop
    assert not change("enable")["auto_apply"]
    sources = []
    for n in range(2):
        first, _ = send(REQUEST, "条纹")
        displayed = call("conversation.get", conversation_id=first["conversation_id"])
        assert displayed["preference_result_id"] == first["preference_result_id"]
        send("改用圆点。", "圆点", PICK, FRAME, reply=first)
        sources.append(first["conversation_id"])
        (item,) = call("preference.list")["items"]
        assert item["support"] == item["corrections"] == n + 1
    assert item["state"] == "active" and item["source"] == "inferred"
    _, requests = send(REQUEST, "条纹")
    assert len(requests) == 1
    assert not any(m.name == "taskmind_preference" for m in requests[-1].messages)
    assert change("auto_on")["auto_apply"]
    used, requests = send(REQUEST, "圆点", USE, MATCH)
    assert any(
        m.name == "taskmind_preference" and "圆点" in m.content
        for m in requests[-1].messages
    )
    assert not requests[-1].tools
    shown = call("conversation.get", conversation_id=used["conversation_id"])
    assert shown["preference_usage"][0]["id"] == item["id"]
    assert not any(m.get("name") == "taskmind_preference" for m in shown["messages"])
    change("pause_auto", item["id"])
    assert not call("conversation.get", conversation_id=used["conversation_id"]).get(
        "preference_usage"
    )
    assert len(send(REQUEST, "条纹")[1]) == 1
    change("allow_auto", item["id"])
    off = change("disable")
    assert not off["enabled"] and not off["auto_apply"] and off["items"]
    assert not change("enable")["auto_apply"]
    call("conversation.delete", conversation_id=sources[0])
    assert call("preference.list")["items"][0]["support"] == 1
    assert not change("forget", item["id"])["items"]
    first, _ = send(REQUEST, "条纹")
    send("改用圆点。", "圆点", PICK, FRAME, reply=first)
    (item,) = call("preference.list")["items"]
    stopped = change("stop", item["id"])["items"][0]
    assert (
        stopped["state"] == "disabled"
        and not stopped["support"]
        and not stopped["value"]
    )
    assert not change("resume", item["id"])["items"]


def test_mixed_profile_task_keeps_workspace_tools_without_profile_values(
    desktop, tmp_path, monkeypatch
):
    call, change, send = desktop
    name = "合成姓名甲"
    (tmp_path / "report.csv").write_text("amount\n417\n", encoding="utf8")
    assert not call("preference.list")["enabled"]
    assert not call("profile.list")["fields"]
    for saved in (False, True):
        if saved:
            call("profile.update", changes={"姓名": name}, expected_revision=0)
            change("enable")
        with monkeypatch.context() as scoped:
            scoped.setattr(profile.ProfileStore, "list_fields", forbid_profile)
            scoped.setattr(profile.ProfileStore, "read", forbid_profile)
            result, requests = send(
                "读取工作区里的 report.csv 统计总额，附上我的姓名。",
                "总额为 417，姓名待填。",
                tool=ToolCall(
                    id="r", name="read_file", arguments={"path": "report.csv"}
                ),
            )
            assert len(requests) == 2
            assert any(t.name == "read_file" for t in requests[0].tools)
            assert any("417" in (m.content or "") for m in requests[1].messages)
            assert name not in str(requests) and name not in str(result)
            assert "taskmind_profile_" not in str(requests)
            assert not result.get("preference_result_id")
            _, mail = send("查一下我的邮箱，列出昨天收到的邮件标题。", "待核对")
            assert mail[0].tools and "taskmind_profile_" not in str(mail)


async def forbid_profile(*args, **kwargs):
    pytest.fail("混合任务不得打开个人资料")


def test_profile_lookup_without_learning_stays_local(desktop):
    call, _, send = desktop
    call("profile.update", changes={"邮箱": "owner@example.test"}, expected_revision=0)
    result, requests = send("请帮我查一下我的邮箱。", "{{邮箱}}")
    assert not requests[0].tools and "taskmind_profile_draft" in str(requests)
    assert "owner@example.test" not in str(requests) + str(result)


def test_profile_fill_is_separate_from_learning(desktop):
    call, change, send = desktop
    change("enable")
    name = "合成姓名甲"
    call("profile.update", changes={"姓名": name}, expected_revision=0)
    result, requests = send("请用我的姓名写一条报名短信。", "报名人{{姓名}}。")
    assert not result.get("preference_result_id")
    assert len(requests) == 1 and not requests[0].tools
    assert any(m.name == "taskmind_profile_draft" for m in requests[0].messages)
    assert name not in str(requests[0].messages)
    assert name not in str(
        call("conversation.get", conversation_id=result["conversation_id"])
    )
    assert call("profile.read", fields=["姓名"])["values"] == {"姓名": name}
    assert not call("preference.list")["items"]


def test_declared_changes_remain_local_and_removable(desktop):
    call, change, send = desktop
    change("enable")
    declared = {
        "kind": "declare",
        "scope": "封面",
        "field": "图案",
        "value": "圆点",
        "quote": "圆点",
    }
    source, _ = send("以后我的封面图案都选圆点，请记住。", "记好了。", declared, FRAME)
    state = call("preference.list")
    (item,) = state["items"]
    assert not state["auto_apply"]
    assert item["source"] == "declared" and item["value"] == "圆点"
    assert "situations" not in item and "events" not in item
    call("conversation.delete", conversation_id=source["conversation_id"])
    assert not call("preference.list")["items"]


def test_unavailable_os_cipher_keeps_host_chat_working(make_app, monkeypatch, tmp_path):  # noqa: F811
    def unavailable():
        raise OSError("offline")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(store, "_WindowsDPAPI", unavailable)
    monkeypatch.setattr(profile, "_WindowsDPAPI", unavailable)
    app, host, adapter = make_app()
    app.state.desktop_token = HEADERS["X-TaskMind-Desktop"]
    with TestClient(app, client=("127.0.0.1", 10032)) as client:
        assert host.preferences is host.profile_store is None
        assert host.conversation_service.decision_policy == "off"
        with client.websocket_connect("/rpc", headers=HEADERS) as ws:
            assert "error" in _rpc_call(ws, 1, "preference.list")[0]
            assert "error" in _rpc_call(ws, 2, "profile.list")[0]
            cid = _require_result(_rpc_call(ws, 3, "conversation.create")[0])[
                "conversation"
            ]["id"]
            result = _require_result(
                _rpc_call(
                    ws,
                    4,
                    "conversation.send",
                    dict(conversation_id=cid, input_id=uuid4().hex, content=HARD),
                )[0]
            )
            assert result["content"] == "已完成" and len(adapter.requests) == 1
