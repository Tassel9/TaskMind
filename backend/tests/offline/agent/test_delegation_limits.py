"""Bounds apply to complete turns, pending bytes and expiration at commit."""

import pytest

from app.delegation.store import Store


@pytest.fixture
def ledger(tmp_path):
    db = Store(tmp_path / "children.sqlite")
    db.initialize()
    return db


@pytest.mark.parametrize(("size", "retained"), [(12, 16), (12000, 3)])
def test_history_is_a_contiguous_suffix(ledger, size, retained):
    sid = ledger.open("owner", "parent", "open")["session_id"]
    for turn in range(19):
        task = str(turn).ljust(size, "x")
        job = ledger.submit("owner", "parent", str(turn), task, sid)["job_id"]
        entry, work = ledger.claim("owner", job)
        assert work["history"] == [
            (str(i).ljust(size, "x"), str(i))
            for i in range(max(0, turn - retained), turn)
        ]
        ledger.finish(job, entry["run_id"], str(turn), {})


def test_pending_bytes_include_utf8_and_retries_do_not_count(ledger):
    sid = ledger.open("owner", "parent", "open")["session_id"]
    for i in range(3):
        ack = ledger.send("owner", "parent", sid, "内" * 4000, "queue", str(i))
    assert ledger.send("owner", "parent", sid, "内" * 4000, "queue", "2") == ack
    with pytest.raises(ValueError, match="full"):
        ledger.send("owner", "parent", sid, "x", "queue", "more")
    job = ledger.submit("owner", "parent", "go", "read", sid)["job_id"]
    entry, work = ledger.claim("owner", job)
    assert work["task"].count("内") == 12000
    ledger.finish(job, entry["run_id"], "done", {}, cursor=work["cursor"])
    assert ledger.send("owner", "parent", sid, "x", "queue", "more")


def test_deadline_at_commit_does_not_roll_back_failure(ledger):
    job = ledger.submit("owner", "parent", "go", "read", None)["job_id"]
    entry, _ = ledger.claim("owner", job)
    with ledger.tx() as db:
        db.execute("UPDATE jobs SET deadline=0 WHERE job=?", (job,))
    for _ in range(2):
        result = ledger.finish(job, entry["run_id"], "late", {})
        assert result["error"] == "deadline" and result["output"] is None
    assert ledger.fetch("owner", job)["status"] == "failed"
    assert len(ledger.inbox("owner", 0, 20)) == 1
