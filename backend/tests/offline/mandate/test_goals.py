"""真实临时工作区和离线邮箱，跨窗口只复用同一份对象授权。"""

import asyncio
from datetime import timedelta

import pytest

from app.connectors.gmail import GmailError
from app.connectors.service import ConnectorService
from app.connectors.store import ConnectorError
from app.mandate import MandateService
from app.mandate.goals import Window
from app.mandate.resources import Budget
from tests.offline.connectors.test_service import MailFixture
from tests.offline.mandate.test_mandate import clock as clock
from tests.offline.mandate.test_mandate import grant
from tests.offline.mandate.test_mandate import service as service


def window(clock, start, end):
    return Window(
        due_at=clock() + timedelta(seconds=start),
        until=clock() + timedelta(seconds=end),
    )


async def schedule(service, gid, clock, **kwargs):
    windows = [window(clock, t, t + 60) for t in (60, 120, 180)]
    return await service.goals.create(gid, "复核（周报）", "UTC", windows, **kwargs)


async def current(service):
    snapshot = await service.goals.snapshot()
    (goal,) = snapshot["goals"]
    assert goal["checks"] == [
        row for row in snapshot["mandates"] if row.get("goal_id") == goal["id"]
    ]
    return goal


async def test_only_confirmed_windows_share_authority_and_budget(service, clock):
    manual = await grant(service, clock, "gmail", background=False)
    with pytest.raises(ConnectorError, match="后台"):
        await schedule(service, manual, clock)
    gid = await grant(service, clock)
    first = window(clock, 60, 120)
    for label, second in (
        ("private@example.test", window(clock, 150, 200)),
        ("冲突", window(clock, 119, 220)),
        ("超授权", window(clock, 120, 3601)),
    ):
        with pytest.raises(ConnectorError):
            await service.goals.create(gid, label, "UTC", [first, second])
    assert not await service.list()
    assert not (await service.goals.snapshot())["goals"]
    budget = Budget(priority=2, checks=2, notifications=1)
    goal = await schedule(service, gid, clock, budget=budget)
    assert goal == await current(service)
    assert goal["budget"]["limits"]["checks"] == 2
    assert goal["budget"]["priority"] == 2
    assert len({c["id"] for c in goal["checks"]}) == 3
    assert "PRIVATE" not in str(goal)
    with pytest.raises(ConnectorError, match="已有"):
        await schedule(service, gid, clock)
    with pytest.raises(ConnectorError, match="持续委托"):
        await service.update(
            goal["checks"][0]["id"], 1, "reschedule", **clock.window(50)
        )
    assert goal == await current(service)


async def test_restart_recovery_and_satisfaction_cancel_future_windows(
    service, clock, tmp_path
):
    gid = await grant(service, clock)
    goal = await schedule(service, gid, clock)
    standalone = await service.create(gid, **clock.window(300, 360))
    clock.advance(60)
    await service.scan()
    (note,) = await service.pull()
    clock.advance(60)
    stale = await service.store.claim(goal["checks"][1]["id"], 1)
    assert stale
    (tmp_path / "PRIVATE-name.txt").write_text("ready", encoding="utf-8")
    api = ConnectorService(
        tmp_path / "db", tmp_path, gmail=MailFixture(), qqmail=MailFixture()
    )
    await api.initialize()
    other = MandateService(api, clock=clock)
    await other.initialize()
    try:
        await other.store.recover()
        await other.scan()
        await service.store.decide(stale, {"status": "unsatisfied"})
        await other.ack(note["notification_id"], "foreground")
        clock.advance(60)
        await other.scan()
        assert not await other.pull()
        after = await current(other)
        assert after["id"] == goal["id"] and after["stop_reason"] == "satisfied"
        sent, done, cancelled = after["checks"]
        assert sent["delivery"] == "acknowledged"
        assert done["status"] == "satisfied" and done["source_at"]
        assert cancelled["status"] is None
        assert cancelled["stop_reason"] == "goal_satisfied"
        assert [v["status"] for v in after["history"]] == ["unsatisfied", "satisfied"]
        assert (await other.list())[-1] == standalone
        assert len(await other.opportunities()) == 2
    finally:
        api.close()


async def test_recheck_keeps_both_facts_and_suppresses_delivery(
    service, clock, tmp_path
):
    gid = await grant(service, clock)
    await schedule(service, gid, clock)
    clock.advance(60)
    await service.scan()
    (tmp_path / "PRIVATE-name.txt").write_bytes(b"data")
    clock.advance(16)
    assert not await service.pull()
    goal = await current(service)
    assert goal["stop_reason"] == "satisfied"
    assert goal["checks"][0]["delivery"] == "cancelled"
    assert [v["status"] for v in goal["history"]] == ["unsatisfied", "satisfied"]
    assert len({v["mandate_id"] for v in goal["history"]}) == 1


async def test_gmail_unknown_then_reply_stops_without_disclosing_metadata(
    service, clock
):
    gid = await grant(service, clock, "gmail")
    await schedule(service, gid, clock)
    mail = service.connectors.gmail
    mail.fail = GmailError("暂时不可用")
    clock.advance(60)
    await service.scan()
    (notice,) = await service.pull()
    assert notice["status"] == "unknown"
    mail.fail = None
    mail.finish.set()
    clock.advance(60)
    await service.scan()
    clock.advance(60)
    await service.scan()
    assert mail.calls == 2 and not await service.pull()
    goal = await current(service)
    assert goal["stop_reason"] == "satisfied"
    assert [v["status"] for v in goal["history"]] == ["unknown", "satisfied"]
    assert "PRIVATE" not in str((goal, notice)) and "@example.test" not in str(goal)


async def test_qqmail_reminds_then_stops_after_reply(service, clock):
    gid = await grant(service, clock, "qqmail")
    await schedule(service, gid, clock)
    mail = service.connectors.qqmail
    mail.replied = False
    mail.finish.set()
    clock.advance(60)
    await service.scan()
    (notice,) = await service.pull()
    assert notice["provider"] == "qqmail" and notice["status"] == "unsatisfied"
    assert "QQ 邮箱" in notice["body"] and "回复" in notice["body"]
    mail.replied = True
    for _ in range(2):
        clock.advance(60)
        await service.scan()
    goal = await current(service)
    assert goal["stop_reason"] == "satisfied" and not await service.pull()
    assert [h["status"] for h in goal["history"]] == ["unsatisfied", "satisfied"]
    assert mail.calls == 2 and not service.connectors.gmail.calls
    assert "PRIVATE" not in str((goal, notice)) and "@example.test" not in str(goal)


@pytest.mark.parametrize("action", ["stop", "handled", "revoke"])
async def test_stop_while_gmail_in_flight_fences_late_response(service, clock, action):
    gid = await grant(service, clock, "gmail")
    goal = await schedule(service, gid, clock)
    mail = service.connectors.gmail
    clock.advance(60)
    run = asyncio.create_task(service.scan())
    try:
        await asyncio.wait_for(mail.reading.wait(), 3)
        if action == "revoke":
            await service.connectors.revoke(gid)
        else:
            await service.goals.update(goal["id"], action)
    finally:
        mail.finish.set()
        await run
    clock.advance(120)
    await service.scan()
    assert not await service.pull() and mail.calls == 1
    result = await current(service)
    assert (
        result["stop_reason"]
        == {"stop": "stopped", "handled": "handled", "revoke": "revoked"}[action]
    )
    assert all(row["state"] == "finished" for row in result["checks"])
    assert not result["history"] and "PRIVATE" not in str(result)
    if action != "revoke":
        assert (await service.connectors.store.require_grant(gid, True))[
            "latest"
        ] is None


async def test_old_action_on_sent_member_stops_pending_and_future(service, clock):
    gid = await grant(service, clock)
    await schedule(service, gid, clock)
    clock.advance(60)
    await service.scan()
    (note,) = await service.pull()
    clock.advance(60)
    await service.scan()
    await service.update(note["mandate_id"], 1, "handled")
    assert not await service.pull()
    result = await current(service)
    sent, pending, future = result["checks"]
    assert result["stop_reason"] == "handled" and sent["handled_at"]
    assert sent["stop_reason"] == "dispatched" and pending["delivery"] == "cancelled"
    assert future["status"] is None and future["stop_reason"] == "handled"


@pytest.mark.parametrize("seconds,reason", [(240, "missed"), (3601, "expired")])
async def test_sleep_past_all_windows_never_reads(service, clock, seconds, reason):
    gid = await grant(service, clock, "gmail")
    await schedule(service, gid, clock)
    clock.advance(seconds)
    await service.scan()
    assert not await service.pull() and not service.connectors.gmail.calls
    assert (await current(service))["stop_reason"] == reason


async def test_skipped_window_then_two_due_windows_each_deliver_once(service, clock):
    gid = await grant(service, clock)
    await schedule(service, gid, clock)
    ids = set()
    for seconds in (120, 60):
        clock.advance(seconds)
        await asyncio.gather(service.scan(), service.scan())
        notes = await asyncio.gather(service.pull(), service.pull())
        assert sum(map(len, notes)) == 1
        ids.add((notes[0] or notes[1])[0]["notification_id"])
    assert len(ids) == 2
    goal = await current(service)
    assert goal["stop_reason"] == "exhausted"
    assert [r["stop_reason"] for r in goal["checks"]] == [
        "missed",
        "dispatched",
        "dispatched",
    ]
    assert len(goal["history"]) == 2


@pytest.mark.parametrize("bucket", ["checks", "rechecks", "notifications"])
async def test_goal_continues_if_only_a_secondary_allowance_runs_out(
    service, clock, bucket
):
    gid = await grant(service, clock)
    created = await schedule(service, gid, clock)
    mid = created["checks"][0]["id"]
    clock.advance(60)
    # Exercise the trigger at the budget ledger's atomic terminal transition.
    async with service.connectors.store.transaction() as db:
        await db.execute(
            "INSERT INTO mandate_usage(id,version,blocked) VALUES(?,1,?) "
            "ON CONFLICT(id,version) DO UPDATE SET blocked=excluded.blocked",
            (mid, bucket),
        )
        await db.execute(
            "UPDATE mandate_checks SET state='finished',"
            "stop_reason='budget_exhausted',stopped_at=? WHERE id=?",
            (clock().isoformat(), mid),
        )
    goal = await current(service)
    assert goal["budget"]["blocked"] == bucket
    if bucket == "checks":
        assert goal["stop_reason"] == "budget_exhausted"
        assert all(c["state"] == "finished" for c in goal["checks"])
    else:
        assert goal["state"] == "active"
        assert all(c["state"] == "scheduled" for c in goal["checks"][1:])
        clock.advance(60)
        await service.scan()
        assert (await current(service))["checks"][1]["status"] == "unsatisfied"
