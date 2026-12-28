import asyncio
from unittest.mock import AsyncMock

import pytest

from app.memory.facts import Fact, identity
from app.memory.fusion import FusionMemory
from app.memory.ledger import FactLedger
from app.models.types import ModelUsage


@pytest.fixture
def book(tmp_path):
    return FactLedger(tmp_path, "scope")


def fact(value, key="owner", topic="project", kind="fact"):
    return Fact(topic=topic, key=key, value=value, quote=f"{key}={value}", kind=kind)


def insert(book, sid, f, *, deps=(), protected=frozenset()):
    t = book.begin(sid, {sid: f.quote}, depends_on=deps)
    return book.commit(t, {sid: (f,)}, protected=protected)


def test_no_false_consensus(book, tmp_path):
    a, b = fact("A"), fact("B")
    other = FactLedger(tmp_path, "scope")
    t = book.begin("job", {"x": a.quote})
    insert(other, "s", b)
    assert book.commit(t, {"x": (a,)}) == 0
    assert book.records() == ()
    opts = book.candidates(identity(a))
    assert set(opts) == {("x", a), ("s", b)}
    insert(other, "s2", fact("C"))
    with pytest.raises(ValueError):
        book.resolve(identity(a), expected=opts, chosen=("x", a), actor="trusted")
    book.resolve(
        identity(a),
        expected=book.candidates(identity(a)),
        chosen=("x", a),
        actor="trusted",
    )
    assert other.records()[0].fact == a
    assert not FactLedger(tmp_path, "different").records()


def test_same_root_group_and_retry(book):
    a, b, c = fact("X"), fact("Y"), fact("Z", "zone")
    sources = {"1": a.quote, "2": b.quote, "3": c.quote}
    t = book.begin("p", sources)
    props = {"1": (a,), "2": (b,), "3": (c,)}
    assert book.commit(t, props) == 1
    assert book.commit(t, props) == 0
    assert book.begin("p", sources) is None
    assert book.records()[0].fact == c
    assert book.conflicts() == (identity(b),)
    with pytest.raises(ValueError):
        book.commit(t, {**props, "3": ()})
    with pytest.raises(ValueError):
        book.begin("p", {"1": "changed"})


def test_late_cancel_and_provenance(book):
    a, b = fact("X"), fact("Y")
    t = book.begin("p", {"1": a.quote, "2": b.quote})
    for bad in ({"1": (a,)}, {"1": (a,), "2": (a,)}):
        with pytest.raises(ValueError):
            book.commit(t, bad)
        assert not book.records()
    assert book.cancel("p")
    with pytest.raises(ValueError):
        book.commit(t, {"1": (a,), "2": (b,)})


def test_dependency_and_protection(book):
    a, b = fact("A"), fact("B")
    assert insert(book, "1", a, protected=frozenset({identity(a)})) == 0
    assert not book.records()
    book.resolve(identity(a), expected=(("1", a),), chosen=("1", a), actor="admin")
    c = fact("C", "client")
    t = book.begin("p", {"w": c.quote}, depends_on=(book.records()[0].version,))
    insert(book, "2", b)
    with pytest.raises(ValueError, match="Stale"):
        book.commit(t, {"w": (c,)})
    assert [r.fact for r in book.records()] == [b]


def test_duplicate_and_pending(book):
    a = fact("A")
    insert(book, "a", a)
    insert(book, "b", a)
    insert(book, "c", fact("B", kind="proposal"))
    assert book.records()[0].sources == ("a", "b")
    assert len(book.records()) == 1
    assert insert(book, "d", fact("C", kind="experience")) == 0


@pytest.mark.asyncio
async def test_partial_failure_never_publishes(book, monkeypatch):
    f = fact("A")
    engine = FusionMemory(book, None)
    first = asyncio.Event()

    async def extract(text, **kwargs):
        if text == f.quote:
            await first.wait()
            return (f,)
        first.set()
        raise ValueError("broken")

    def mock():
        return AsyncMock(extract=extract, usage=ModelUsage(total_tokens=8))

    monkeypatch.setattr(engine, "extractor", mock)
    with pytest.raises(ValueError, match="broken") as e:
        await asyncio.wait_for(
            engine.learn_many("p", {"s": f.quote, "bad": "other"}), 3
        )
    assert e.value.usage.total_tokens == 16
    assert not book.records()


def test_alternate_proof_and_transitive_invalidation(book, tmp_path):
    a, b, c, d, e = (fact(letter, letter) for letter in "ABCDE")
    for sid, f in zip("abc", (a, b, c), strict=True):
        insert(book, sid, f)
    insert(book, "ab", d, deps=(1, 2))
    insert(book, "ac", d, deps=(1, 3))
    insert(book, "d", e, deps=(4,))
    book.drain()
    assert len(book.grouped()["project"]) == 5
    assert book.withdraw("b")
    assert len(book.records()) == 4
    assert book.records()[1].sources == ("ac",)
    old = book.claim()
    assert book.withdraw("a")
    reopened = FactLedger(tmp_path, "scope")
    assert not reopened.finish(old)
    assert reopened.grouped() == {"project": [[3, "C".casefold(), "C", "fact"]]}
    reopened.drain()
    insert(book, "another-a", a)
    assert {r.fact.value for r in book.records()} == {"A", "C"}


def test_withdraw_before_dispatch_and_recovery(book):
    f = fact("A")
    ticket = book.begin("p", {"1": f.quote})
    assert book.withdraw("1")
    with pytest.raises(ValueError):
        book.commit(ticket, {"1": (f,)})
    with pytest.raises(ValueError):
        book.begin("p", {"1": f.quote})
    insert(book, "2", f)
    expired = book.claim(seconds=-1)
    valid = book.claim()
    assert valid.token > expired.token
    assert not book.finish(expired)
    assert book.finish(valid)
    assert not book.finish(valid)
    insert(book, "3", fact("B"))
    assert book.withdraw("3")
    assert not book.records()
    assert not book.grouped()


def test_withdraw_last_source_never_leaks_old_quote(book):
    f = fact("ABC")
    b = f.model_copy(update={"quote": f.quote + " from B"})
    insert(book, "0", b)
    insert(book, "1", f)
    assert book.records()[0].fact.quote == b.quote
    book.withdraw("0")
    assert book.records()[0].fact.quote == f.quote


def test_revoke_contested_dependency(book):
    a, b, c = fact("A"), fact("B", "other"), fact("C")
    insert(book, "a", a)
    insert(book, "b", b)
    key = identity(a)
    insert(book, "c", c, deps=(2,), protected=frozenset({key}))
    options = book.candidates(key)
    assert len(options) == 2 and book.conflicts() == (key,)
    book.withdraw("b")
    assert not book.candidates(key)
    assert not book.conflicts()
    with pytest.raises(ValueError):
        book.resolve(key, expected=options, chosen=("c", c), actor="admin")
    assert book.records()[0].fact == a


def test_changing_kind_needs_new_version(book):
    a = fact("A")
    prior = identity(a)
    exp = fact("A", kind="experience")
    insert(book, "1", a)
    insert(book, "2", exp)
    book.resolve(
        prior, expected=book.candidates(prior), chosen=("2", exp), actor="admin"
    )
    assert book.withdraw("1")
    assert book.records()[0].fact == exp


def test_derived_source_cannot_supersede_own_dependency(book):
    insert(book, "a", fact("A"))
    with pytest.raises(ValueError, match="own dependencies"):
        insert(book, "b", fact("B"), deps=(1,))
    assert book.records()[0].fact.value == "A"


def test_disallow_foreign_identifier(book):
    f = Fact(topic="模块", key="告警 P1X", value="x", quote="告警 P1Z=x")
    with pytest.raises(ValueError, match="Identifier"):
        insert(book, "a", f)


@pytest.mark.asyncio
async def test_revoke_during_query(book):
    f = fact("owner")
    insert(book, "f", f)

    class Delayed:
        async def embed_documents(self, texts):
            return tuple((1, 0) for _ in texts)

        async def embed_query(self, q):
            book.withdraw("f")
            return (1, 0)

    engine = FusionMemory(book, None, embedding=Delayed())
    assert await engine.context("owner") is None


@pytest.mark.asyncio
async def test_retrieval_fallback_and_cutoff(book):
    for i in range(10):
        insert(book, str(i), fact(f"code{i}", key=f"key{i}"))
    engine = FusionMemory(
        book,
        None,
        embedding=AsyncMock(embed_documents=AsyncMock(side_effect=OSError("offline"))),
    )
    msg = await engine.context("key1")
    assert msg and "code1" in msg.content and "code9" not in msg.content
    assert await engine.context("unrelated") is None


@pytest.mark.parametrize("parallel", [True, False])
def test_identical_declaration_with_different_topic_granularity(book, parallel):
    def candidate(topic, value):
        return Fact(
            topic=topic,
            key="审核人",
            value=value,
            quote=f"结算项目的风控组确认审核人是{value}。",
        )

    a = candidate("结算项目", "张三")
    b = candidate("结算项目风控组", "李四")
    if parallel:
        t = book.begin("root", {"a": a.quote, "b": b.quote})
        book.commit(t, {"a": (a,), "b": (b,)})
    else:
        t = book.begin("root", {"b": b.quote})
        insert(book, "a", a)
        book.commit(t, {"b": (b,)})
    assert not book.records()
    assert len(book.conflicts()) == 1
    assert {x.value for _, x in book.candidates(book.conflicts()[0])} == {
        "张三",
        "李四",
    }
    c = candidate("结算项目风控组", "王五")
    insert(book, "c", c)
    assert not book.records()
    assert len(book.candidates(book.conflicts()[0])) == 3


def test_different_explicit_modules_never_align(book):
    a = Fact(
        topic="海云项目",
        key="状态",
        value="待办",
        quote="海云项目研发组确认状态为待办。",
    )
    b = Fact(
        topic="海云项目测试组",
        key="状态",
        value="通过",
        quote="海云项目测试组确认状态为通过。",
    )
    t = book.begin("r", {"a": a.quote, "b": b.quote})
    assert book.commit(t, {"a": (a,), "b": (b,)}) == 2
    assert not book.conflicts()
