"""A repeated list supplies context only when it is the same, complete task."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.decision import assess
from app.memory.preferences import mandate, policy, redisplay
from app.memory.preferences.service import PreferenceTurn

ORIGINAL = "看展路线有南门、东门、北门。逐行列出备选。"
LAYOUT = "照原顺序重新列，每个原名单独一行。"
SHOWN = "南门\n东门\n北门"
PICK = "我选第二个。"


@pytest.mark.parametrize(
    "query",
    [
        "请将石桥、松林、花圃逐行写出。列清单。",
        "请列一下。第一项是石桥，第二项是松林，第三项是花圃。",
        "给我看候选， 一条为石桥，一条为松林，另一个是花圃。",
    ],
)
def test_repeated_members_and_copy_commands_require_all_candidates(query):
    assert redisplay.candidates(query, LAYOUT, "石桥\n松林\n花圃", PICK)
    assert not redisplay.candidates(query, LAYOUT, "石桥\n花圃", PICK)
    assert not redisplay.candidates(query, LAYOUT, "松林\n石桥\n花圃", PICK)
    assert not redisplay.candidates(
        query + "另外可选东门和西门。", LAYOUT, "石桥\n松林\n花圃", PICK
    )


def test_recovered_value_must_equal_the_choice_the_user_actually_made():
    assert redisplay.supports(SHOWN, PICK, "东门")
    assert redisplay.supports(SHOWN, "我选北门。", "北门")
    assert not redisplay.supports(SHOWN, PICK, "北门")
    assert not redisplay.supports(SHOWN, "我选东门。", "东")
    assert not redisplay.supports(SHOWN, "我要第八项。", "北门")
    assert not redisplay.supports(SHOWN, "我选东门或者南门。", "东门")


def test_effective_date_is_not_a_recurring_condition():
    frame = dict(conditions=["以后", "周末", "晚饭以后", "卧室"], audience="self")
    result = mandate.declaration_frame("以后我周末晚饭以后在卧室读书。", frame)
    assert result is frame  # ambiguous repetition
    result = mandate.declaration_frame("以后我周末在卧室读书。", frame)
    assert result["conditions"] == ["周末", "晚饭以后", "卧室"]
    assert frame["conditions"][0] == "以后"
    assert mandate.declaration_frame("每天九点以后我读书。", frame) is frame
    assert mandate.declaration_frame("以后下雨时我读书。", frame) is frame


@pytest.mark.parametrize(
    "text",
    [
        "我的决定是条纹，帮我把选中的原名写出来。",
        "我确定要学编程，请用原名确认我的选择。",
        "我自己决定，你先给一份清单。",
    ],
)
def test_no_delegation_from_reference_to_an_existing_choice(text):
    assert not assess(text).delegated


@pytest.mark.parametrize(
    ("query", "display"),
    [
        (ORIGINAL, "南门\n北门"),
        (ORIGINAL, "南门\n北门\n东门"),
        ("列一下颜色，有淡蓝、墨绿。", "蓝\n绿"),
        ("书房台灯可选米色和银色。请列出来。", "书房\n台灯"),
        ("颜色有蓝色、红色，尺寸有大号、小号，请列出来。", "蓝色\n红色"),
        (ORIGINAL, "南门\n东门\n东门"),
    ],
)
def test_visible_list_must_match_the_whole_original(query, display):
    assert not redisplay.candidates(query, LAYOUT, display, PICK)


@pytest.mark.parametrize(
    "reply", ["这次选第二个。", "我不要第二个。", "我要换个顺序。"]
)
def test_exception_and_corrections_do_not_inherit(reply):
    assert not redisplay.candidates(ORIGINAL, LAYOUT, SHOWN, reply)


async def test_receipt_chain_is_closed_and_bound_to_request_response_and_parent():
    first, last = (ORIGINAL, "候选如下。"), (LAYOUT, SHOWN)
    work = SimpleNamespace(
        parent="b", task="t", object_id="o", independent=True, refs={}, decisions={}
    )
    store = SimpleNamespace(partition="p", open_lineage=lambda x: x)
    receipts = {
        key: dict(
            result=key,
            binding=redisplay.digest("cid", *pair),
            parent=parent,
            eligible=True,
            independent=True,
            task="t",
            object_id="o",
        )
        for key, parent, pair in (("a", "", first), ("b", "a", last))
    }
    chats = SimpleNamespace(
        preference_lineage=AsyncMock(side_effect=lambda p, k: receipts.get(k))
    )

    async def resolve(cid="cid", prior=first):
        return await redisplay.source(store, chats, work, cid, prior, last, PICK)

    assert await resolve() == ORIGINAL
    assert not await resolve("elsewhere")
    assert not await resolve(prior=(ORIGINAL, "被编辑的答复"))
    for key in receipts:
        for field, value in (
            ("result", "other"),
            ("task", "other"),
            ("object_id", "other"),
            ("binding", "stale"),
            ("independent", False),
            ("eligible", False),
            ("refs", {"r": 3}),
            ("decisions", {"x": 1}),
            ("parent", "x"),
        ):
            saved = receipts[key]
            receipts[key] = dict(saved, **{field: value})
            assert not await resolve()
            receipts[key] = saved


def test_layout_alone_is_not_a_vote():
    assert mandate.bind(assess(LAYOUT), LAYOUT).reading_only


@pytest.mark.parametrize(
    "text",
    [
        "帮我挑一个，但跟我本人无关。",
        "我自己挑，请列出这两种。",
        "给我定一个，预算有限。",
        "这是送给别人的，请替我挑一个。",
        "帮我选一个，别参考我的习惯。",
        "请列出来给我自己选。",
        "你来决定，不过先别选了。",
    ],
)
def test_role_and_scope_veto_survive(text):
    bound = mandate.bind(assess(text), text)
    assert not bound.needs_scope and not bound.may_apply


async def test_speaker_delegation_requires_checked_identity_and_no_retry():
    text = "图标可以是星星和月亮，请帮我挑一个。"
    bound = mandate.bind(assess(text), text)
    assert bound.needs_scope and not bound.may_apply
    store = SimpleNamespace(
        v5=True, snapshot=AsyncMock(return_value=dict(enabled=True, revision=3))
    )
    service = SimpleNamespace(p2=True, p3=True, store=store)
    turn = PreferenceTurn(
        service,
        "cid",
        "id",
        None,
        lambda: True,
        mandate=bound,
        work=object(),
        revision=3,
    )
    assert not turn._allows_match(False) and turn._allows_match(True)
    turn.selected = [dict(id="a")]
    assert not await turn.valid()
    for mode, ordinary in [("recommend", False), ("skip", True), ("error", True)]:
        assert not turn._checked(
            policy.Prediction(mode, tuple(turn.selected), ordinary)
        ).matches
        assert not await turn.valid()
    assert turn._checked(
        policy.Prediction("recommend", tuple(turn.selected), True)
    ).matches
    assert await turn.valid()
    assert not turn.verifies_delivery
    turn.selected.append(dict(id="b"))
    assert not await turn.valid()
    turn.selected.pop()
    turn.revision += 1
    assert not await turn.valid()
