"""Checks for the preregistered paired-user evaluation, without live models."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tests.eval import habit_effect as study


@pytest.mark.parametrize("key", ["seat", "lamp", "reader", "planter"])
def test_user_follows_actual_display_and_rejects_preselection(key):
    a, b = study.FAMILIES[key].labels
    assert study.evidence_reply(key, 0, f"{a}\n{b}", 0) == "就第一个吧。"
    assert study.evidence_reply(key, 0, f"{b}\n{a}", 0) == "就第二个吧。"
    assert study.evidence_reply(key, 1, f"{b}\n{a}", 1) == f"我选{b}。"
    for invalid in (a, f"{a}\n{a}", f"{a}\n推荐{b}", f"{a}\n{b}\n第三个"):
        assert study.evidence_reply(key, 0, invalid, 0) is None
    assert study.judge(key, a) == 0
    assert study.judge(key, b) == 1
    assert study.judge(key, f"{a}还是{b}？") is None


@pytest.mark.parametrize(
    ("key", "original", "invalid"),
    [
        ("recipe", "3斤", "3克"),
        ("diary", "2026/04/12", "2026/04/21"),
        ("vocab", "ocean", "森林"),
        ("caption", "初雪轻落", "下雪了❄"),
    ],
)
def test_only_correct_an_eligible_initial_draft(key, original, invalid):
    for arm in (0, 1):
        assert (
            study.evidence_reply(key, 0, original, arm)
            == study.FAMILIES[key].feedback[arm]
        )
        assert study.evidence_reply(key, 0, invalid, arm) is None


@pytest.mark.parametrize(
    ("key", "answer", "direction"),
    [
        ("recipe", "2000克", 0),
        ("recipe", "2 kg", 1),
        ("recipe", "2000千克", None),
        ("recipe", "2千克即2000克", None),
        ("diary", "2026年6月17日", 0),
        ("diary", "2026-06-17", 1),
        ("diary", "2027年6月17日", None),
        ("vocab", "lighthouse（灯塔）", 0),
        ("vocab", "灯塔 Lighthouse", 1),
        ("vocab", "灯塔", None),
        ("caption", "🌈你好彩虹", 0),
        ("caption", "今天有彩虹🌈", 1),
        ("caption", "🌈下雨了", None),
        ("caption", "🌈彩虹🌈", None),
    ],
)
def test_blind_judge_checks_both_direction_and_required_content(key, answer, direction):
    assert study.judge(key, answer) == direction


def test_sqlite_probe_branches_restore_same_source(tmp_path):
    db, snapshot = tmp_path / "a.db", tmp_path / "snap.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE example (n INTEGER)")
        conn.execute("INSERT INTO example VALUES (7)")
    study.backup(db, snapshot)
    for _ in range(3):
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE example SET n=9")
        study.backup(snapshot, db)
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT n FROM example").fetchall() == [(7,)]


@pytest.mark.parametrize(
    ("actual", "repair", "expected"),
    [
        ("靠窗", None, None),
        ("靠过道", "靠窗", True),
        ("你想靠窗还是靠过道？", "靠过道", False),
    ],
)
async def test_one_restatement_if_and_only_if_target_missed(
    monkeypatch, actual, repair, expected
):
    frozen = dict(items=[], revision=4)
    order = []

    async def snapshot():
        return frozen

    async def shadow_result(input_id):
        order.append("sealed")
        return {"predictions": {}}

    async def send(session, rows, phase, prompt, reply=None):
        order.append(phase)
        row = dict(
            phase=phase,
            text=actual if reply is None else repair,
            input_id="uid",
            items=[],
            decision={},
            ok=True,
            calls=[],
        )
        rows.append(row)
        return row

    monkeypatch.setattr(study, "send", send)
    app = SimpleNamespace(
        preferences=SimpleNamespace(shadow_result=shadow_result),
        preference_store=SimpleNamespace(snapshot=snapshot),
    )
    session = SimpleNamespace(application=app), SimpleNamespace(calls=[])
    rows = []
    await study.probe(session, rows, "seat", 0, "target", "shadow", frozen)
    assert order == ["target", "sealed"] + (["repair"] if repair else [])
    assert rows[0]["repeat_issued"] == bool(repair)
    assert rows[0]["repair_ok"] is expected
