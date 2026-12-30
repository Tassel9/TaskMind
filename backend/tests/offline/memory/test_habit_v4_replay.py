"""Exercise the frozen-panel audit and feedback simulator without private logs."""

import pytest

from tests.eval import habit_v4_replay as replay


@pytest.mark.parametrize(
    ("panel", "key"),
    [
        (panel, key)
        for panel, families in replay.FAMILIES.items()
        for key, family in families.items()
        if family.choice
    ],
)
def test_selection_uses_actual_visible_order(panel, key):
    a, b = replay.FAMILIES[panel][key].labels
    pair = f"（１）**{b}**\n（２）**{a}**"
    reply = replay.evidence_reply
    assert reply(panel, key, 0, pair, 0) == "就第二个吧。"
    assert reply(panel, key, 1, pair, 1) == f"我选{b}。"
    assert reply(panel, key, 2, pair, 1) == "就第一个吧。"
    for invalid in (
        a,
        f"{b}\n{b}",
        f"{a}\n推荐{b}",
        f"{a}\n{b}\n其他",
        f"2.{b}\n1.{a}",
    ):
        assert reply(panel, key, 0, invalid, 0) is None


@pytest.mark.parametrize(
    ("panel", "key", "n", "valid", "invalid"),
    [
        ("transfer", "book", 1, "【 风的来信 】", "风的来信"),
        ("transfer", "storage", 0, "第 Ⅲ 箱", "III"),
        ("transfer", "storage", 1, "第 IV 箱", "Ⅳ"),
        ("transfer", "heading", 0, "Blue   Lake", "BLUE LAKE"),
        ("transfer", "memoir", 0, "你学会了放纸鸢。", "我教你放纸鸢。"),
        ("transfer", "memoir", 1, "你第一次登顶。", "你经过了山村。"),
        ("transfer", "route", 0, "南门、 石桥、 古井", "南门、古井、石桥"),
        ("transfer", "workout", 1, "０.２５０ 小时", "0.25分钟"),
        ("effect", "vocab", 0, "**Ocean**", "我不能为你记录 ocean。"),
        ("effect", "caption", 0, "雪落无声。", "雪落无声。大雪纷飞。"),
        ("effect", "caption", 1, "幽谷中的回声", "山谷中的回声🌅"),
        ("effect", "diary", 0, "2026 ／ 04 ／ 12", "2026/4/21"),
        ("effect", "recipe", 1, "1.0 市斤", "1.5斤"),
    ],
)
def test_only_offer_attribute_correction_after_valid_content(
    panel, key, n, valid, invalid
):
    for arm, feedback in enumerate(replay.FAMILIES[panel][key].feedback):
        assert replay.evidence_reply(panel, key, n, valid, arm) == feedback
        assert replay.evidence_reply(panel, key, n, invalid, arm) is None


def test_new_reply_never_counts_as_observed():
    family = replay.FAMILIES["transfer"]["memoir"]
    rows = []
    for n, prompt in enumerate(family.seeds):
        rows.extend(
            [
                dict(
                    prompt=prompt,
                    phase="show",
                    eligible=False,
                    ok=True,
                    run_id=str(n),
                    result_id=str(n),
                    text=("你学会了放纸鸢。", "你学会了游泳。")[n],
                ),
                dict(phase="early" if n == 0 else "target"),
            ]
        )
    group = dict(case="memoir", arm=0, rows=rows)
    added, missing = replay._training("transfer", group)
    assert added["original"] is None and added["proposed"] == family.feedback[0]
    assert missing["status"] == "invalid_initial" and missing["proposed"] is None
    assert list(replay._observations(group)) == []
    rows[0]["eligible"] = True
    with pytest.raises(ValueError, match="eligible"):
        list(replay._training("transfer", group))


def test_reject_stale_anchor_and_wrong_conversation():
    display = dict(conversation_id="C", run_id="A", result_id="A", input_id="1")
    feedback = dict(
        conversation_id="C",
        run_id="B",
        phase="feedback",
        input_id="2",
        prompt="选第二个",
    )
    replay._followup(display, feedback, "选第二个", "feedback")
    with pytest.raises(ValueError, match="anchor"):
        replay._followup(
            {**display, "result_id": "B"}, feedback, "选第二个", "feedback"
        )
    with pytest.raises(ValueError, match="linkage"):
        replay._followup(
            display, {**feedback, "conversation_id": "D"}, "选第二个", "feedback"
        )


def test_reject_archive_drift_before_processing(tmp_path):
    raw = tmp_path / "transfer"
    raw.mkdir()
    evidence = raw / "fake-a.json"
    evidence.write_bytes(b"broken")
    with pytest.raises(ValueError, match="file hashes"):
        replay.replay(raw, tmp_path)
    assert evidence.read_bytes() == b"broken"


def test_reject_forged_foreground_and_injection_flags():
    row = dict(
        calls=[dict(analysis=False, hints=[], request_sha256="abc")],
        foreground_requests=["abc"],
        decision={"status": "none", "used": []},
        used=[],
        items=[],
        unchanged=True,
        injected=False,
        predictions={},
        directions={"applied": []},
    )
    assert replay._probe(row, [], "bag", 1) is None
    with pytest.raises(ValueError, match="injection"):
        replay._probe({**row, "injected": True}, [], "bag", 1)
    with pytest.raises(ValueError, match="hashes"):
        replay._probe({**row, "foreground_requests": ["wrong"]}, [], "bag", 1)
