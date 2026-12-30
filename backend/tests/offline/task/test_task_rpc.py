"""Task Desktop RPC 的会话隔离测试。"""

from types import SimpleNamespace

import pytest

from app.server.rpc.connection import _to_jsonable
from app.server.rpc.dispatcher import RpcContext, RpcDispatcher
from app.server.rpc.methods import tasks as tasks_rpc
from app.server.rpc.protocol import JsonRpcError, RpcErrorCode
from app.task import FileTaskStore
from app.task.models import ResultGrant
from app.verification import CsvSum, DeliveryRequirement, FrozenDelivery

pytestmark = pytest.mark.asyncio


async def test_task_list_only_returns_current_conversation(tmp_path) -> None:
    store = FileTaskStore(tmp_path / "tasks")
    await store.initialize()
    task_a = await store.create(title="会话 A 任务", owner_conversation_id="conv-a")
    await store.create(title="会话 B 任务", owner_conversation_id="conv-b")
    ctx = RpcContext(SimpleNamespace(task_store=store), SimpleNamespace())

    result = await tasks_rpc.task_list({"conversation_id": "conv-a"}, ctx)

    assert [task.id for task in result["tasks"]] == [task_a.id]
    assert all(task.owner_conversation_id == "conv-a" for task in result["tasks"])


async def test_task_list_requires_conversation_id(tmp_path) -> None:
    store = FileTaskStore(tmp_path / "tasks")
    await store.initialize()
    ctx = RpcContext(SimpleNamespace(task_store=store), SimpleNamespace())

    with pytest.raises(JsonRpcError) as exc_info:
        await tasks_rpc.task_list({}, ctx)

    assert exc_info.value.code == RpcErrorCode.INVALID_PARAMS


@pytest.mark.parametrize(
    "method,status",
    [
        ("task.get", "pending"),
        ("task.list", "pending"),
        ("task.plan_accept", "active"),
        ("task.plan_reject", "cancelled"),
    ],
)
@pytest.mark.parametrize("desktop", [False, True])
async def test_private_delivery_fields_follow_verified_connection(
    tmp_path,
    method,
    status,
    desktop,
) -> None:
    store = FileTaskStore(tmp_path / "tasks")
    await store.initialize()
    task = await store.create(title="周报", goal="交付", owner_conversation_id="writer")
    frozen = FrozenDelivery(
        root_run_id="initial",
        workspace_id="private",
        binding="only-on-desktop",
        requirement=DeliveryRequirement(path="report.md", exact_content="待确认的稿件"),
        initial="missing",
    )
    grant = ResultGrant(
        grant_id="a" * 32,
        producer_id="b" * 32,
        run_id="source-run",
        version="calculation",
        input_version="csv-v1",
        artifact_id="source-artifact",
    )
    await store._write(
        task.model_copy(
            update={
                "delivery": frozen,
                "dependencies": (grant,),
                "review_required": True,
            }
        )
    )
    dispatcher = RpcDispatcher()
    tasks_rpc.register(dispatcher)
    socket = SimpleNamespace(
        desktop_session="verified" if desktop else None, is_closed=False
    )
    ctx = RpcContext(SimpleNamespace(task_store=store), socket)
    args = (
        {"conversation_id": "writer"} if method == "task.list" else {"task_id": task.id}
    )
    # 消息体中的伪造标记不能替代连接身份。
    result = await dispatcher.dispatch(method, {**args, "desktop_session": "fake"}, ctx)
    wire = _to_jsonable(result)
    visible = wire["tasks"][0] if method == "task.list" else wire["task"]
    saved = await store.get(task.id)
    assert saved.delivery == frozen and saved.dependencies == (grant,)
    assert visible["status"] == status
    assert visible["review_required"] is True
    assert visible == saved.model_dump(
        mode="json", exclude=set() if desktop else {"dependencies", "delivery"}
    )


@pytest.mark.parametrize(
    "socket",
    [
        SimpleNamespace(),
        SimpleNamespace(desktop_session="verified", is_closed=True),
        SimpleNamespace(desktop_session="verified"),
        SimpleNamespace(desktop_session=" ", is_closed=False),
        SimpleNamespace(desktop_session=True, is_closed=False),
    ],
)
async def test_missing_or_inactive_session_cannot_read_csv_contract(
    tmp_path,
    socket,
) -> None:
    store = FileTaskStore(tmp_path / "tasks")
    await store.initialize()
    task = await store.create(title="汇总", owner_conversation_id="math")
    delivery = FrozenDelivery(
        root_run_id="original",
        workspace_id="private",
        initial="missing",
        input_version="source-version",
        requirement=DeliveryRequirement(
            path="sum.md", csv_sum=CsvSum(path="sensitive.csv", column="amount")
        ),
    )
    await store._write(task.model_copy(update={"delivery": delivery}))
    ctx = RpcContext(SimpleNamespace(task_store=store), socket)
    result = await tasks_rpc.task_get({"task_id": task.id}, ctx)
    assert _to_jsonable(result)["task"] == task.model_dump(mode="json")
