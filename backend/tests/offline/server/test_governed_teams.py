"""Offline team authorization, replay and accounting with disposable accounts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from time import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.server.governed import identity, teams, teams_admin
from app.server.governed.identity import AuthenticationError, IdentityStore
from app.server.governed.journal import Journal
from app.server.governed.session import ServerSession
from app.server.rpc import (
    INVALID_STATE,
    JsonRpcError,
    RpcContext,
    RpcDispatcher,
    RpcErrorCode,
)

_PASSWORD = "synthetic membership fixture"


class _Team:
    def __init__(self, path):
        self.path = path
        self.store = IdentityStore(path)
        self.journal = Journal(path)
        self.dispatcher = RpcDispatcher()
        self.dispatcher.authorize = teams.require
        teams.register(self.dispatcher)
        self.store.bootstrap("root", _PASSWORD)
        self.tokens = {}
        for name in (
            "root",
            "owner",
            "manager",
            "runner",
            "checker",
            "reader",
            "other",
        ):
            if name != "root":
                self.store.create_user(name, _PASSWORD)
            self.tokens[name] = self.store.login(name, _PASSWORD)[0]
        self.team = self.call(
            self.session("owner"), "team.create", name="alpha", organization="org"
        )["team"]
        self.space = self.team["workspace_id"]
        self.owner = self.session("owner", self.space)

    def session(self, name, space=None):
        token = self.tokens[name]
        return ServerSession(self.store, self.store.authenticate(token, space), token)

    def call(self, session, method, **params):
        ctx = RpcContext(None, SimpleNamespace(session=session), request_id=1)
        return asyncio.run(self.dispatcher.dispatch(method, params, ctx))

    def add(self, name, role):
        self.call(self.owner, "team.set_member", username=name, role=role)
        return self.session(name, self.space)

    def submit(self, session, key=None):
        return self.journal.request(
            session.principal,
            "job.submit",
            {
                "title": "synthetic title",
                "description": "private-input",
                "request_key": key or uuid4().hex,
            },
            "v1",
        )


@pytest.fixture
def group(tmp_path, monkeypatch):
    # Password work factor has separate tests. No credentials leave this database.
    monkeypatch.setattr(identity, "_ROUNDS", 1)
    return _Team(tmp_path / "accounts.sqlite3")


def test_explicit_workspace_required_even_for_server_and_organization_admin(group):
    private = group.session("owner")
    admin = group.session("root")
    org = group.team["organization_id"]
    assert group.call(admin, "team.list") == {"teams": []}
    with pytest.raises(teams.WorkspaceDenied):
        group.session("root", group.space)
    with pytest.raises(JsonRpcError):
        group.call(admin, "team.create", name="other", organization_id=org)
    beta = group.call(private, "team.create", name="beta", organization_id=org)["team"]
    assert beta["organization"] == "org"
    assert beta["workspace_id"] != group.space
    assert len(group.call(private, "team.list")["teams"]) == 2
    root = group.add("root", "viewer")
    assert not root.principal.is_admin
    assert group.session("root").principal == admin.principal
    with pytest.raises(teams.WorkspaceDenied):
        group.session("root", beta["workspace_id"])
    with pytest.raises(teams.WorkspaceDenied):
        group.session("root", private.principal.workspace_id)
    for method in (
        "team.members",
        "team.audit",
        "job.submit",
        "device.list",
        "writer.memory.get",
        "agent.run",
        "task.list",
        "agent.publish",
        "cluster.status",
    ):
        with pytest.raises(JsonRpcError) as exc:
            teams.require(root.principal, method)
        assert exc.value.code == INVALID_STATE
    private_job = group.submit(private)
    assert group.journal.list(root.principal) == []
    with pytest.raises(JsonRpcError):
        group.journal.get(root.principal, private_job["id"])
    job = group.submit(group.owner)
    assert group.journal.get(root.principal, job["id"])["title"] == job["title"]
    assert (
        group.journal.list(group.session("owner", beta["workspace_id"]).principal) == []
    )
    assert [j["id"] for j in group.journal.list(private.principal)] == [
        private_job["id"]
    ]


def test_role_limits_and_explicit_change_of_owner(group):
    manager = group.add("manager", "admin")
    viewer = group.add("reader", "viewer")
    group.call(manager, "team.set_member", username="reader", role="runner")
    assert not asyncio.run(viewer.active())
    with pytest.raises(JsonRpcError):
        group.journal.list(viewer.principal)
    for method, args in (
        ("team.remove", {"username": "owner"}),
        ("team.set_member", {"username": "owner", "role": "viewer"}),
        ("team.set_member", {"username": "manager", "role": "runner"}),
        ("team.set_member", {"username": "other", "role": "admin"}),
        ("team.transfer", {"username": "manager"}),
        ("team.quota", {"quota": 42}),
    ):
        with pytest.raises(JsonRpcError):
            group.call(manager, method, **args)
    with pytest.raises(JsonRpcError):
        group.submit(manager)
    with pytest.raises(JsonRpcError):
        group.call(group.owner, "team.transfer", username="other")
    group.call(group.owner, "team.transfer", username="reader")
    assert not asyncio.run(group.owner.active())
    assert group.session("owner", group.space).principal.role == "admin"
    owner = group.session("reader", group.space)
    assert owner.principal.role == "owner"
    group.call(owner, "team.remove", username="owner")
    with pytest.raises(teams.WorkspaceDenied):
        group.session("owner", group.space)
    assert group.call(group.session("owner"), "team.list")["teams"] == []


def test_revoked_runner_and_approver_cannot_resume_after_rejoining(group):
    runner = group.add("runner", "runner")
    checker = group.add("checker", "approver")
    job = group.submit(runner)
    group.journal.change(job, "pending", expires_at=int(time()) + 600)
    data = {"job_id": job["id"], "decision": "approve", "request_key": "approval"}
    with pytest.raises(JsonRpcError):
        group.journal.request(runner.principal, "job.decide", data, "v1")
    decision = group.journal.request(checker.principal, "job.decide", data, "v1")
    assert decision["status"] == "publishing"
    assert group.store.approval_active(
        checker.principal.user_id, group.space, job["id"]
    )
    assert not group.store.approval_active(
        group.owner.principal.user_id, group.space, job["id"]
    )
    # Setting the same role is idempotent. Removing it is permanent for this job.
    assert group.add("runner", "runner").principal == runner.principal
    assert group.store.execution_owner(runner.principal.user_id, group.space, job["id"])
    for username, role in (("checker", "approver"), ("runner", "runner")):
        group.call(group.owner, "team.remove", username=username)
        group.add(username, role)
    reopened = IdentityStore(group.path)
    assert not asyncio.run(runner.active())
    assert not reopened.approval_active(
        checker.principal.user_id, group.space, job["id"]
    )
    assert not reopened.execution_owner(
        runner.principal.user_id, group.space, job["id"]
    )
    with pytest.raises(JsonRpcError):
        group.journal.request(checker.principal, "job.decide", data, "v1")
    assert group.submit(group.session("runner", group.space))["status"] == "queued"


def test_transfer_requires_run_authority_and_fences_stale_owner_and_request(group):
    runner = group.add("runner", "runner")
    group.add("reader", "viewer")
    job = group.submit(runner, "submission")
    manager = group.add("manager", "admin")
    for target in ("reader", "other", "manager", "runner"):
        with pytest.raises(JsonRpcError):
            group.call(manager, "team.transfer_job", job_id=job["id"], username=target)
    assert (
        group.journal.get(manager.principal, job["id"])["user_id"]
        == runner.principal.user_id
    )
    group.call(manager, "team.transfer_job", job_id=job["id"], username="owner")
    assert group.store.execution_owner(
        group.owner.principal.user_id, group.space, job["id"]
    )
    assert not group.store.execution_owner(
        runner.principal.user_id, group.space, job["id"]
    )
    with pytest.raises(JsonRpcError):
        group.journal.change(job, "running")
    with pytest.raises(JsonRpcError):
        group.submit(runner, "submission")
    with pytest.raises(JsonRpcError):
        group.journal.request(runner.principal, "job.cancel", {"job_id": job["id"]}, "")
    group.journal.request(manager.principal, "job.cancel", {"job_id": job["id"]}, "")
    with pytest.raises(JsonRpcError):
        group.call(
            group.owner, "team.transfer_job", job_id=job["id"], username="runner"
        )
    audit = group.call(group.owner, "team.audit")
    assert audit["used"] == 1
    assert audit["usage"][0]["username"] == "runner"
    assert audit["usage"][0]["status"] == "cancelled"
    assert any(
        e["target"] == job["id"] and e["detail"] == "owner" for e in audit["events"]
    )


def test_service_is_locked_to_one_team_and_revocable_without_password(
    group, monkeypatch
):
    manager = group.add("manager", "admin")
    service = group.call(
        manager, "team.service_create", name="scheduled", ttl_seconds=60
    )
    token, uid, name = service["token"], service["user_id"], service["username"]
    group.tokens[name] = token
    runner = group.session(name)
    assert runner.principal.is_service and runner.principal.role == "runner"
    assert runner.principal.workspace_id == group.space
    assert runner.principal == group.session(name, group.space).principal
    assert token.encode() not in group.path.read_bytes()
    assert token not in str(group.call(manager, "team.audit"))
    with group.store._db() as db:
        placeholder = db.execute(
            "SELECT workspace_id FROM users WHERE user_id=?", (uid,)
        ).fetchone()[0]
    for space in (placeholder, group.session("owner").principal.workspace_id):
        with pytest.raises(teams.WorkspaceDenied):
            group.session(name, space)
    for method in (
        "team.create",
        "team.transfer",
        "team.members",
        "job.decide",
        "agent.run",
    ):
        with pytest.raises(JsonRpcError):
            teams.require(runner.principal, method)
    with pytest.raises(AuthenticationError):
        group.store.login(name, _PASSWORD)
    with pytest.raises(JsonRpcError):
        group.call(group.owner, "team.set_member", username=name, role="approver")
    other = group.call(group.session("other"), "team.create", name="other")["team"]
    with pytest.raises(JsonRpcError):
        group.call(
            group.session("other", other["workspace_id"]),
            "team.service_revoke",
            username=name,
        )
    job = group.submit(runner)
    assert group.store.execution_owner(uid, group.space, job["id"])
    with monkeypatch.context() as patch:
        patch.setattr(teams, "time", lambda: service["expires_at"])
        assert not group.store.execution_owner(uid, group.space, job["id"])
        with pytest.raises(AuthenticationError):
            group.store.authenticate(token)
    group.call(manager, "team.service_revoke", username=name)
    with pytest.raises(AuthenticationError):
        group.store.authenticate(token)
    assert not group.store.execution_owner(uid, group.space, job["id"])
    assert not asyncio.run(runner.active())


def test_concurrent_quota_deduplicates_retries_and_rolls_back_rejected_jobs(
    group, monkeypatch
):
    runner = group.add("runner", "runner")
    group.call(group.owner, "team.quota", quota=2)
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = list(pool.map(lambda _: group.submit(runner, "retry"), range(4)))
        assert len({job["id"] for job in first}) == 1
        group.journal.change(first[0], "failed", tokens=19)

        def attempt(index):
            try:
                return group.submit(runner, f"next-{index}")
            except JsonRpcError as exc:
                assert "quota" in exc.message
                return None

        accepted = list(pool.map(attempt, range(5)))
    assert sum(job is not None for job in accepted) == 1
    assert group.submit(runner, "retry")["status"] == "failed"
    assert len(group.journal.list(runner.principal)) == 2
    audit = group.call(group.owner, "team.audit")
    assert audit["quota"] == audit["used"] == 2
    assert "private-input" not in str(audit)
    assert sum(r["tokens"] for r in audit["usage"]) == 19
    assert {r["status"] for r in audit["usage"]} == {"failed", "queued"}
    now = int(time()) + 86400
    for module in (teams, teams_admin):
        monkeypatch.setattr(module, "time", lambda: now)
    assert group.call(group.owner, "team.audit")["used"] == 0
    assert group.submit(runner)["status"] == "queued"
    group.call(group.owner, "team.quota", quota=0)
    with pytest.raises(JsonRpcError):
        group.submit(runner)


def test_invalid_mutation_fields_and_cross_workspace_targets(group):
    for method, params in (
        ("team.service_create", {"ttl_seconds": 59, "name": "test"}),
        ("team.quota", {"quota": True}),
        ("team.create", {"name": "   "}),
        ("team.create", {"name": "a", "organization": "org\n"}),
        ("team.set_member", {"username": "reader", "role": "owner"}),
        ("team.members", {"workspace_id": group.space}),
        ("team.transfer_job", {"job_id": "bad", "username": "other"}),
    ):
        with pytest.raises(JsonRpcError) as err:
            group.call(group.owner, method, **params)
        assert err.value.code == RpcErrorCode.INVALID_PARAMS
    assert len(group.call(group.owner, "team.members")["members"]) == 1
    private_job = group.submit(group.session("owner"))
    with pytest.raises(JsonRpcError):
        group.call(
            group.owner, "team.transfer_job", job_id=private_job["id"], username="owner"
        )
