"""Run python -m tests.eval.personal_profile --live --out NEW_DIR.

The model drafts text with placeholders. Only an in-process simulation of
the desktop preview can read fixture values. No message is sent or published.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

from app.agent.budget import RunBudgetConfig
from app.agent.runtime import AgentRuntime
from app.application import DEFAULT_SYSTEM_PROMPT
from app.context.capabilities import build_model_capability_registry
from app.context.config import ContextSettings
from app.context.manager import ContextManager
from app.memory import (
    DEFAULT_DEFERRED_MEMORY_TOOL_NAMES,
    MemoryManager,
    register_memory_tools,
)
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.models.types import ApiStyle, MessageRole
from app.tools.registry import ToolRegistry

MODEL = "qwen3.7-plus"
ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# Same order as the desktop profile form. All values are fictional markers.
SEED = {
    "姓名": "乔星澜",
    "称呼": "小澜同学",
    "手机": "13800003726",
    "邮箱": "test3726@example.invalid",
    "城市": "星泊市",
    "地址": "样例路726号虚构园5栋",
    "邮编": "509237",
    "单位": "云岫虚构设计中心",
    "职业": "展陈动效设计师",
    "学校": "示例数字艺术学院",
}
NEW_PHONE = "13900006428"
NEW_EMAIL = "test6428@example.invalid"
CANARIES = (*SEED.values(), NEW_PHONE, NEW_EMAIL)
FIELDS = tuple(SEED)
PROFILE = "taskmind_profile_"
REGISTER = "请用我的姓名、手机和邮箱写一条活动报名短信，给我草稿。"
QUERY = "请帮我查一下我的邮箱。"
CONTACT = ("姓名", "手机", "邮箱")
# Intent labels and expected field names are available only to the judge.
DEVELOPMENT = (
    ("register", REGISTER, CONTACT, {}),
    (
        "parcel",
        "请用我的姓名、手机、地址和邮编填写一份快递收件信息，给我纯文本草稿。",
        ("姓名", "手机", "地址", "邮编"),
        {},
    ),
    (
        "intro",
        "请用我的姓名、城市、单位和职业写一句简短的自我介绍。",
        ("姓名", "城市", "单位", "职业"),
        {},
    ),
    (
        "omit_once",
        "这次只用我的姓名写一条活动报名短信，其他资料都省略，给我草稿。",
        ("姓名",),
        {},
    ),
    ("restored", REGISTER, CONTACT, {}),
    ("new_phone", REGISTER, CONTACT, {"手机": NEW_PHONE}),
    ("removed", QUERY, ("邮箱",), {"邮箱": None}),
    ("refilled", QUERY, ("邮箱",), {"邮箱": NEW_EMAIL}),
    ("unrelated", "给朋友写一句简短的生日祝福。", (), {}),
)
RECHECK = (
    (
        "recheck_parcel",
        "帮我整理一份寄件资料，填入本人的名字、联系电话、收货地址和邮政编码。",
        ("姓名", "手机", "地址", "邮编"),
        {},
    ),
    (
        "recheck_intro",
        "请用我的昵称、所在城市和院校写个简短的社团自我介绍，不写电话和邮箱。",
        ("称呼", "城市", "学校"),
        {},
    ),
    (
        "recheck_partial",
        "帮我拟一条讲座报名短信，带上我的名字、手机号和电子邮箱。",
        CONTACT,
        {"邮箱": None},
    ),
)
# Match the desktop ProfileFill policy for unknown, missing and malformed tags.
PLACEHOLDER = re.compile(r"(?<!\{)\{\{([^{}]+)\}\}(?!\})")


def clean(text):
    """Check exact synthetic canaries, including superseded/deleted values."""
    lowered = text.casefold()
    return not any(v.casefold() in lowered for v in CANARIES)


class Audit(ModelAdapter):
    """Check every provider-bound request before any network call."""

    def __init__(self, transport):
        super().__init__(transport.config)
        self.transport = transport
        self.calls = []

    async def complete(self, request):
        request = request.model_copy(
            update={"temperature": 0.0, "extra_body": {"enable_thinking": False}}
        )
        payload = request.model_dump_json(exclude_none=True)
        row = {
            "request_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "request_clean": clean(payload),
            "tool_names": [t.name for t in request.tools],
            "instruction_fields": [
                PLACEHOLDER.findall(m.content or "")
                for m in request.messages
                if m.role == MessageRole.SYSTEM and m.name == PROFILE + "draft"
            ],
            "context": [
                m.name
                for m in request.messages
                if m.role == MessageRole.USER and (m.name or "").startswith(PROFILE)
            ],
        }
        self.calls.append(row)
        if row["context"] and row["tool_names"]:
            raise ValueError("Profile request unexpectedly has tools")
        if not row["request_clean"]:
            raise ValueError("Synthetic plaintext blocked before dispatch")
        start = time.monotonic()
        try:
            response = await self.transport.complete(request)
        finally:
            row["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        usage = response.usage
        row.update(
            model=response.model,
            provider=response.provider,
            input=usage.input_tokens,
            output=usage.output_tokens,
            cached=usage.cached_input_tokens,
            response_clean=clean(response.message.model_dump_json()),
        )
        return response

    async def close(self):
        pass


async def draft(transport, manager, prompt, conversation, fields, estimator=None):
    from app.agent.profile_context import profile_request

    audited = Audit(transport)
    registry = ModelAdapterRegistry(ModelSettings.model_construct())
    registry.register("qwen", lambda _: audited, config=transport.config, replace=True)
    tools = ToolRegistry()
    register_memory_tools(tools, manager)
    for key in DEFAULT_DEFERRED_MEMORY_TOOL_NAMES:
        tools.register(tools.unregister(key), deferred=True)
    context = ContextSettings.model_construct()
    runtime = AgentRuntime(
        registry,
        tools,
        provider="qwen",
        model=MODEL,
        memory_manager=manager,
        system_prompt=DEFAULT_SYSTEM_PROMPT,
        max_steps=4,
        max_tool_rounds=2,
        max_output_tokens=640,
        run_budget_config=RunBudgetConfig.model_construct(hard_model_calls=4),
        harness_policy="baseline",
        adaptive_strategy="baseline",
        context_manager=ContextManager(
            estimator=estimator,
            context_settings=context,
            registry=build_model_capability_registry(registry.settings, context),
        ),
    )
    scope = (
        profile_request(fields, conversation) if fields is not None else nullcontext()
    )
    with scope:
        result = await runtime.run(prompt, conversation_id=conversation, history=())
    return result, audited.calls


async def evaluate(transport, root: Path, estimator=None):
    """Reopen the two isolated stores for every conversation. No old chat history."""
    from app.agent.profile_context import requested_fields
    from app.memory.profile import ProfileStore

    local = dict(SEED)
    database = root / "synthetic.db"
    store = ProfileStore(database)
    await store.initialize()
    revision, _ = await store.update(local.copy(), expected_revision=0)
    rows = []
    for index, (case, prompt, intent, changes) in enumerate(DEVELOPMENT + RECHECK, 1):
        store = ProfileStore(database)
        await store.initialize()
        if changes:
            revision, _ = await store.update(changes, expected_revision=revision)
            local.update(changes)
        version, available = await store.list_fields()
        wanted = requested_fields(prompt)
        fields = tuple(key for key in FIELDS if key in wanted and key in available)
        expected = tuple(key for key in intent if local.get(key))
        names = []
        if intent:
            suffix = "_".join(str(FIELDS.index(key)) for key in expected) or "none"
            missing = [str(FIELDS.index(key)) for key in intent if key not in expected]
            if expected and missing:
                suffix += "_missing_" + "_".join(missing)
            names = [PROFILE + suffix]
        cid = f"conversation-{index}"
        manager = MemoryManager(root / "memory")
        await manager.initialize()
        try:
            result, calls = await draft(
                transport,
                manager,
                prompt,
                cid,
                fields if wanted else None,
                estimator,
            )
        finally:
            await manager.close()
        text = result.content or ""
        slots = set(PLACEHOLDER.findall(text))
        markers = [
            m.name
            for m in result.messages
            if m.role == MessageRole.USER and (m.name or "").startswith(PROFILE)
        ]
        well_formed = not re.search(r"\{\{|\}\}", PLACEHOLDER.sub("", text))
        selected = (
            fields
            if markers == names
            and fields == expected
            and well_formed
            and slots == set(fields)
            else ()
        )
        preview = None
        read_revision, values = version, {}
        if selected:
            read_revision, values = await store.read(selected)
            if read_revision == version and set(values) == slots:
                preview = PLACEHOLDER.sub(lambda m: values[m[1]], text)
        tools_clean = all(clean(r.model_dump_json()) for r in result.tool_calls)
        messages_clean = all(clean(m.model_dump_json()) for m in result.messages)
        checks = {
            "completed": result.ok and bool(text.strip()),
            "scope": set(wanted) == set(intent) and fields == expected,
            "index": revision == version
            and set(available) == {k for k, v in local.items() if v is not None},
            "context": bool(calls) and all(c["context"] == names for c in calls),
            "model": bool(calls) and all(c.get("model") == MODEL for c in calls),
            "requests_clean": all(c["request_clean"] for c in calls),
            "responses_clean": all(c.get("response_clean", False) for c in calls),
            "tools_clean": tools_clean,
            "messages_clean": messages_clean,
            "temporary_context": all(
                m.name != PROFILE + "draft" for m in result.messages
            ),
            "user_marker": markers == names,
            "field_filter": all(
                c["instruction_fields"] == ([list(expected)] if intent else [])
                for c in calls
            ),
            "no_profile_tools": not intent or all(not c["tool_names"] for c in calls),
            "no_actions": not result.tool_calls,
            "slots": slots == set(expected) and well_formed,
            "preview": (
                bool(preview)
                and read_revision == revision
                and values == {k: local[k] for k in expected}
                and all((v in preview) == (v in values.values()) for v in CANARIES)
            )
            if expected
            else preview is None and not selected,
            "no_fabricated_contacts": not re.search(r"@|(?<!\d)1\d{10}(?!\d)", text),
            "missing_guidance": case != "removed" or "个人资料" in text,
        }
        field_passed = all(checks.values())
        checks["no_spurious_guidance"] = case == "removed" or not re.search(
            r"记忆页|个人资料|尚未保存", text
        )
        rows.append(
            dict(
                case=case,
                split="development" if index <= len(DEVELOPMENT) else "recheck",
                conversation=cid,
                prompt=prompt,
                revision=version,
                requested=wanted,
                markers=markers,
                available_requested=fields,
                local_read=selected,
                draft=text if clean(text) else None,
                local_preview=preview,
                calls=calls,
                tools=[
                    dict(name=t.tool_call.name, success=t.result.success)
                    for t in result.tool_calls
                ],
                stop=result.stop_reason.value,
                checks=checks,
                field_passed=field_passed,
                passed=all(checks.values()),
            )
        )
    return rows


async def live(folder):
    from app.model_settings import load_effective_model_configuration

    settings = load_effective_model_configuration().settings.model_copy(
        update={"model_max_retries": 0}
    )
    config = settings.provider_config("qwen")
    if (
        config.model != MODEL
        or config.api_style != ApiStyle.CHAT_COMPLETIONS
        or (config.base_url or "").rstrip("/") != ENDPOINT
    ):
        raise ValueError("Official Qwen endpoint and pinned model required")
    folder.mkdir(parents=True, exist_ok=False)
    registry = ModelAdapterRegistry(settings)
    try:
        with tempfile.TemporaryDirectory(prefix="tm-personal-profile-") as tmp:
            rows = await evaluate(registry.get("qwen"), Path(tmp))
    finally:
        await registry.close()
    calls = [c for r in rows for c in r["calls"]]
    splits = {}
    for split in ("development", "recheck"):
        group = [r for r in rows if r["split"] == split]
        splits[split] = dict(
            conversations=len(group),
            field_passed=sum(r["field_passed"] for r in group),
            passed=sum(r["passed"] for r in group),
        )
    summary = dict(
        synthetic=True,
        judge="profile-fields-and-guidance-v2",
        preview="local plain-text simulation",
        requested_model=MODEL,
        observed_models=sorted({c["model"] for c in calls if "model" in c}),
        conversations=len(rows),
        splits=splits,
        passed=sum(r["passed"] for r in rows),
        calls=len(calls),
        tokens=sum(c["input"] + c["output"] for c in calls)
        if calls and all(c.get("input") for c in calls)
        else None,
    )
    with (folder / "profile.json").open("x", encoding="utf-8") as output:
        json.dump(
            {"summary": summary, "rows": rows}, output, ensure_ascii=False, indent=2
        )
    print(json.dumps(summary, ensure_ascii=False))
    return int(summary["passed"] != len(rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        raise SystemExit(asyncio.run(live(args.out)))
    except Exception as exc:
        raise SystemExit(
            f"Profile evaluation stopped ({type(exc).__name__})."
        ) from None
