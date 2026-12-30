import pytest

from app.harness.rsi.verification import finalize_request
from tests.offline.harness.test_rsi_launch import Launch, call, done, play
from tests.offline.harness.test_rsi_verification import edit, session


def fence(body):
    return "\x60\x60\x60json\r\n" + body + "\r\n\x60\x60\x60"


async def test_one_json_block_only_resolves_verified_receipts():
    check = session()
    check.seen.add("dev-07")
    for i in (1, 2):
        check.allowed_on_turn = True
        await check.execute(edit(i))
    expected = [dict(max_matches=6, context_lines=2)]
    for answer in [
        '{"keep":[1,2]}',
        fence('{"keep":[1,2]}'),
        " \n" + fence('{"keep":[2]}') + "\n",
    ]:
        assert check.select(answer) == expected
    assert check.select(fence('{"keep":[]}')) == []
    check.internal_error = True
    with pytest.raises(ValueError):
        check.select(fence('{"keep":[2]}'))


@pytest.mark.parametrize(
    "raw",
    [
        "ok" + fence('{"keep":[]}'),
        fence('{"keep":[]}') + "ok",
        fence('{"keep":[]}') + fence('{"keep":[]}'),
        fence('{"keep":[],"keep":[]}'),
        fence('{"keep":[],"policy":{}}'),
        fence('{"keep":[1]}'),
        fence('{"keep":[false]}'),
        fence('{"keep":[]}').replace("json", "python"),
        fence('{"keep":[]}') + " " * 490,
        ' {"keep":[]} {"keep":[]} ',
    ],
)
def test_fence_never_relaxes_validation(raw):
    with pytest.raises(ValueError):
        session().select(raw)


async def test_closing_contract_only_after_two_actions():
    _, requests = await play(
        Launch(),
        [
            call(1, "verify_candidate", **edit(1, "dev-00")),
            call(2, "verify_candidate", **edit(2, "dev-00")),
            done(),
        ],
    )
    assert len(requests) == 3
    for r in requests[:2]:
        assert not any("本轮只交付" in (m.content or "") for m in r.messages)
        with pytest.raises(ValueError):
            finalize_request(r)
    assert requests[2].messages[-1].role == "system"
    assert "本轮只交付" in requests[2].messages[-1].content
    assert not requests[2].tools
