"""Application：TaskMind 的 composition root（统一依赖装配）。

CLI（``app.models.chat``）与 TaskMind Host（``app.server``）共用这一份
“初始化并持有全部运行依赖”的逻辑，避免各自复制一套 wiring。

生命周期：

    app = Application(provider=..., model=...)
    await app.start()   # 建库、建工具表、启动 MCP / Scheduler
    ...                 # 使用 app.conversation_service 等
    await app.close()   # 关闭 Scheduler / MCP / 模型适配器

职责边界：
- 只负责“装配与生命周期”，不实现 Agent 业务逻辑；
- 不重造 ConversationService / RunManager / AgentRuntime 的任何行为；
- CLI 特有的交互（输入循环、打印、命令解析）仍留在 CLI。
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.agent.budget import RunBudgetConfig
from app.agent.events import AgentEventHandler
from app.agent.post_run_processor import PostRunProcessor
from app.agent.runtime import AgentRuntime
from app.approval import (
    DesktopApprovalGate,
    SQLiteApprovalStore,
)
from app.artifact import (
    ArtifactService,
    SQLiteArtifactStore,
    register_artifact_tools,
)
from app.automation import (
    AutomationScheduler,
    SQLiteAutomationStore,
    register_automation_tools,
)
from app.checkpoint import SQLiteCheckpointStore
from app.computer import (
    ComputerHostStatus,
    ComputerLeaseHook,
    ComputerLeaseManager,
    ComputerRuntime,
    ComputerSessionManager,
    register_computer_tools,
)
from app.connectors.service import ConnectorService
from app.context import (
    ContextManager,
    ContextSettings,
    ContextSummaryModelConfig,
    ConversationReducer,
    ModelContextSummarizer,
    SQLiteConversationSummaryStore,
)
from app.context.capabilities import build_model_capability_registry
from app.context.desktop import DesktopContextBudget
from app.conversation import (
    DEFAULT_DATABASE_PATH,
    SQLiteConversationStore,
)
from app.conversation.coordinator import ConversationOperationCoordinator
from app.conversation.lifecycle import ConversationLifecycleService
from app.conversation.service import ConversationService
from app.conversation.tools import register_history_tools
from app.delegation.control import Collaboration
from app.evidence import (
    EvidenceRecorder,
    SQLiteEvidenceStore,
    register_evidence_tools,
)
from app.mandate import MandateService
from app.mcp import (
    DEFAULT_MCP_CONFIG_PATH,
    MCPClientManager,
    MCPConfigurationError,
    MCPConfigurationStore,
    MCPStatusTool,
)
from app.mcp.commands import available_mcp_tools
from app.memory import (
    DEFAULT_DEFERRED_MEMORY_TOOL_NAMES,
    DEFAULT_MEMORY_DIR,
    MemoryEmbeddingSettings,
    MemoryMaintenanceConfig,
    MemoryMaintenanceReflector,
    MemoryManager,
    MemoryReflectionConfig,
    OpenAICompatibleEmbeddingAdapter,
    PostRunMemoryReflector,
    build_embedding_adapter,
    register_memory_tools,
)
from app.memory.preferences.service import PreferenceService
from app.memory.preferences.store import PreferenceError, PreferenceStore
from app.memory.profile import ProfileError, ProfileStore
from app.model_settings import (
    ModelSettingsService,
    load_effective_model_configuration,
)
from app.model_settings.models import ModelRoleSettings
from app.models.config import ModelSettings
from app.models.registry import ModelAdapterRegistry
from app.models.types import ModelProvider
from app.run import RunManager, RunStatus, SQLiteRunStore
from app.run.ownership import DatabaseOwner
from app.sandbox import SandboxSupervisor
from app.skill_learning import (
    SkillCandidateStore,
    SkillLearningService,
    SkillLearningSettings,
    register_skill_learning_tools,
)
from app.skills import (
    SkillContextProvider,
    SkillSettings,
    SkillStore,
    register_skill_tools,
)
from app.skills.discovery import (
    DEFAULT_PROJECT_SKILLS_DIR,
    DEFAULT_USER_SKILLS_DIR,
)
from app.skills.presets import install_presets
from app.task import (
    DEFAULT_TASKS_DIR,
    FileTaskStore,
    TaskContextProvider,
    TaskToolOutputAttributionResolver,
    register_task_tools,
)
from app.tools import (
    ConsoleApprovalGate,
    PermissionPolicyEngine,
    SQLitePermissionRuleStore,
    ToolRegistry,
    build_builtin_tool_registry,
    describe_safe_rule,
)
from app.tools.builtin._workspace import workspace_root_path
from app.tools.builtin.web_images import WebImageReader
from app.trace import SQLiteTraceStore

if TYPE_CHECKING:
    from app.delegation import Supervisor

logger = logging.getLogger("taskmind.application")

# 默认按需暴露的工具（不进入模型 schema，需 tool_search 搜索后激活）。
_DEFERRED_TOOL_NAMES = frozenset(
    {
        "http_request",
        *DEFAULT_DEFERRED_MEMORY_TOOL_NAMES,
    }
)

DEFAULT_SYSTEM_PROMPT = (
    "你是 TaskMind，一个本地运行的智能助理。请使用用户的语言回答。"
    "调用工具时优先使用已有结果；网页搜索通常只需一到两次，获得可用结果后"
    "立即整理回答，不要为了追求完美而反复改写相同查询。"
    "只有用户目标确实依赖实时或外部信息、或者需要操作本地环境时才调用工具；"
    "普通知识问答、能力说明，以及请求的工具不存在时直接如实回答，不要为了"
    "试探或确认而调用搜索、文件或其他无关工具。"
    "当用户明确要求记录任务，或工作复杂、需要多个步骤或跨多轮跟踪时，"
    "调用 task_create。一个用户整体目标通常只创建一个 Task，目标内部的阶段、"
    "模块和动作应拆为该 Task 的 Steps；只有彼此独立、可分别完成和关闭的目标"
    "才创建多个 Task。简单的一次性问题不要创建任务。完成任务步骤、计划"
    "变化或任务状态变化后调用 task_update，必要时用 task_get/task_list"
    "重新确认任务状态。"
    "模型当前看到的是受预算控制的工作上下文，不等于原始事实已被删除。"
    "当摘要缺少旧对话中的用户约束或决定时，用 tool_search 激活 history_search/"
    "history_read；当历史工具输出被截断、清理或摘要时，激活 evidence_search/"
    "evidence_read 按需取回不可变原文。无法取回时如实说明，不要凭摘要补造。"
    "如果生成了用户需要保留、下载或查看的文件（如报告、CSV、代码、图片），"
    "在最终回答前调用 artifact_publish 发布它；如果最终交付的是结果链接，"
    "也用 artifact_publish 发布。普通中间文件、临时文件、Trace、"
    "Computer Screenshot 不要发布为 Artifact；没有实际交付物时不要调用"
    "artifact_publish。"
)


def select_provider(
    settings: ModelSettings,
    requested: str | None,
) -> ModelProvider:
    """在已配置的 provider 中选择一个（显式指定 / 默认 / 唯一）。"""

    configured = settings.configured_providers()

    if requested is not None:
        provider = ModelProvider(requested)
        if provider not in configured:
            raise ValueError(
                f"Provider '{provider.value}' is not configured in backend/.env."
            )
        return provider

    if settings.model_default_provider in configured:
        return settings.model_default_provider
    if len(configured) == 1:
        return configured[0]
    if not configured:
        raise ValueError("No model provider is configured in backend/.env.")
    names = ", ".join(provider.value for provider in configured)
    raise ValueError(
        f"Multiple providers are configured ({names}); use --provider to select one."
    )


def title_from_content(content: str) -> str:
    """从第一条用户消息生成会话标题（CLI / Server 共用）。"""

    title = " ".join(content.split()).strip()
    return title[:40] or "新会话"


def _mark_deferred_tools(
    registry: ToolRegistry,
    names: frozenset[str],
) -> None:
    """把不常用工具标记为按需暴露（不进入模型 schema，可 tool_search 激活）。"""

    for name in names:
        tool = registry.unregister(name)
        registry.register(tool, deferred=True)


class Application:
    """统一创建并持有 TaskMind 的全部运行依赖。"""

    def __init__(
        self,
        *,
        provider: ModelProvider | str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        database: str | Path = DEFAULT_DATABASE_PATH,
        tasks_dir: str | Path = DEFAULT_TASKS_DIR,
        mcp_config: str | Path = DEFAULT_MCP_CONFIG_PATH,
        memory_dir: str | Path | None = None,
        skills_user_dir: str | Path | None = None,
        skills_project_dir: str | Path | None = None,
        install_skill_presets: bool = False,
        max_steps: int = 12,
        max_tool_rounds: int = 15,
        max_output_tokens: int | None = None,
        run_budget_config: RunBudgetConfig | None = None,
        settings: ModelSettings | None = None,
        registry: ModelAdapterRegistry | None = None,
        shared_event_handler: AgentEventHandler | None = None,
        memory_reflection_config: MemoryReflectionConfig | None = None,
        memory_maintenance_config: MemoryMaintenanceConfig | None = None,
        context_summary_config: ContextSummaryModelConfig | None = None,
        skill_learning_settings: SkillLearningSettings | None = None,
        desktop_approval: bool = False,
        computer_runtime: ComputerRuntime | None = None,
        computer_host_status: ComputerHostStatus | None = None,
        workspace_root: str | Path | None = None,
    ) -> None:
        self.database = Path(database).expanduser().resolve()
        self.tasks_dir = Path(tasks_dir).expanduser().resolve()
        self.workspace_root = workspace_root_path(workspace_root)
        self.profile_store: ProfileStore | None = ProfileStore(self.database)
        self.preference_store: PreferenceStore | None = None
        self.preferences: PreferenceService | None = None
        self.connectors = ConnectorService(self.database, self.workspace_root)
        self.mandates = MandateService(self.connectors)
        self._database_owner: DatabaseOwner
        self._shutdown_task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self.mcp_config = Path(mcp_config).expanduser().resolve()
        self.mcp_config_store = MCPConfigurationStore(
            self.mcp_config, trust_db=self.database.parent / "mcp-host-trust.sqlite3"
        )
        self.memory_dir = (
            Path(memory_dir).expanduser().resolve() if memory_dir is not None else None
        )
        self.skills_user_dir = (
            Path(skills_user_dir).expanduser().resolve()
            if skills_user_dir is not None
            else None
        )
        self.skills_project_dir = (
            Path(skills_project_dir).expanduser().resolve()
            if skills_project_dir is not None
            else None
        )
        self._install_skill_presets = install_skill_presets
        # ``None`` 表示使用产品默认提示词；空字符串仍保留为显式关闭入口。
        self.system_prompt = (
            DEFAULT_SYSTEM_PROMPT if system_prompt is None else system_prompt
        )
        self.max_steps = max_steps
        self.max_tool_rounds = max_tool_rounds
        self.max_output_tokens = max_output_tokens
        self._run_budget_config = run_budget_config
        effective_model_configuration = (
            load_effective_model_configuration()
            if settings is None and registry is None
            else None
        )
        self._memory_reflection_config = memory_reflection_config or (
            effective_model_configuration.reflection
            if effective_model_configuration is not None
            else None
        )
        self._memory_maintenance_config = memory_maintenance_config or (
            effective_model_configuration.maintenance
            if effective_model_configuration is not None
            else None
        )
        self._context_summary_config = context_summary_config or (
            effective_model_configuration.summary
            if effective_model_configuration is not None
            else None
        )
        self._skill_learning_settings = skill_learning_settings
        # True = DesktopApprovalGate（Host）；False = ConsoleApprovalGate（CLI）。
        self.desktop_approval = desktop_approval
        # Computer Runtime 由入口注入；None 时不注册 computer_* 工具。
        self._computer_runtime = computer_runtime
        # Computer Host 状态（bootstrap 产物；None = 未配置 Computer）。
        self.computer_host_status = computer_host_status
        self.settings = settings or (
            effective_model_configuration.settings
            if effective_model_configuration is not None
            else ModelSettings()
        )
        self.model_settings_service = ModelSettingsService()
        self.vision = (
            getattr(effective_model_configuration, "vision", None)
            or ModelRoleSettings()
        )
        self.active_model_roles: dict[str, dict[str, object]] = {}
        self.host_restart_callback: Callable[[], None] | None = None
        self.needs_model_setup = (
            registry is None
            and provider is None
            and model is None
            and os.getenv("TASKMIND_DESKTOP_MANAGED") == "1"
            and not self.settings.configured_providers()
        )
        if registry is not None:
            # 测试注入的离线 registry：provider 直接取传入值（不校验 .env）。
            self.registry = registry
            self.provider: str = (
                provider.value if isinstance(provider, ModelProvider) else provider
            ) or "fake"
            self.model: str = model or "fake-model"
        elif self.needs_model_setup:
            # 首次打开仍可管理设置和核对邮件。保留空注册表，允许显式选择
            # 稍后发现的本地模型，后台任务不会自行把它当作默认模型。
            self.registry = ModelAdapterRegistry(self.settings)
            self.provider = "未配置"
            self.model = "请选择模型"
            self._memory_reflection_config = MemoryReflectionConfig(enabled=False)
            self._memory_maintenance_config = MemoryMaintenanceConfig(enabled=False)
            self._context_summary_config = ContextSummaryModelConfig(enabled=False)
        else:
            self.registry = ModelAdapterRegistry(self.settings)
            selected = select_provider(
                self.settings,
                provider.value if isinstance(provider, ModelProvider) else provider,
            )
            self.provider = selected.value
            config = self.settings.provider_config(selected)
            self.model = model or config.model

        # 全局共享事件观察者（Server 在 start() 前注入 Desktop 广播 handler）。
        self.shared_event_handler = shared_event_handler

        # Post-Run 后台任务（Memory Reflection 等）由 Application 统一管理生命周期。
        self.post_run_processor = PostRunProcessor()

        # 在 start() 中构建的依赖。
        self.conversation_store: SQLiteConversationStore | None = None
        self.summary_store: SQLiteConversationSummaryStore | None = None
        self.evidence_store: SQLiteEvidenceStore | None = None
        self.trace_store: SQLiteTraceStore | None = None
        self.checkpoint_store: SQLiteCheckpointStore | None = None
        self.rule_store: SQLitePermissionRuleStore | None = None
        self.policy_engine: PermissionPolicyEngine | None = None
        self.approval_store: SQLiteApprovalStore | None = None
        self.approval_gate: Any | None = None
        self.desktop_approval_gate: DesktopApprovalGate | None = None
        self.artifact_store: SQLiteArtifactStore | None = None
        self.artifact_service: ArtifactService | None = None
        self.computer_runtime: ComputerRuntime | None = None
        self.computer_lease: ComputerLeaseManager | None = None
        self.computer_session: ComputerSessionManager | None = None
        self.tool_registry: ToolRegistry | None = None
        self.subagents: Collaboration | None = None
        self.task_store: FileTaskStore | None = None
        self.memory_manager: MemoryManager | None = None
        self.memory_embedding_adapter: OpenAICompatibleEmbeddingAdapter | None = None
        self.skill_store: SkillStore | None = None
        self.skill_context_provider: SkillContextProvider | None = None
        self.skill_learning: SkillLearningService | None = None
        self.memory_reflector: PostRunMemoryReflector | None = None
        self.memory_maintenance_reflector: MemoryMaintenanceReflector | None = None
        self.memory_reflection_enabled = True
        self.memory_maintenance_enabled = True
        self.context_summarizer: ModelContextSummarizer | None = None
        self.mcp_manager: MCPClientManager | None = None
        self.mcp_statuses: tuple[Any, ...] = ()
        self.mcp_error: str | None = None
        self.runtime: AgentRuntime | None = None
        self.run_store: SQLiteRunStore | None = None
        self.run_manager: RunManager | None = None
        self.conversation_service: ConversationService | None = None
        self.conversation_lifecycle: ConversationLifecycleService | None = None
        self.automation_store: SQLiteAutomationStore | None = None
        self.automation_scheduler: AutomationScheduler | None = None
        self.reconciled_runs: tuple[Any, ...] = ()

        self._started = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def subagent_supervisor(self) -> Supervisor | None:
        return self.subagents.current if self.subagents else None

    async def start(self) -> None:
        """初始化全部 store，装配工具 / Runtime / Service / Scheduler。"""

        async with self._lifecycle_lock:
            if self._started:
                return
            # 接管要早于任何可能改写检查点、运行或审批的启动动作。
            self._database_owner = DatabaseOwner(self.database)
            self._database_owner.acquire()
            try:
                await self._start_owned()
            except BaseException:
                self._database_owner.release()
                raise

    async def _start_owned(self) -> None:
        database = self.database
        conversation_store = SQLiteConversationStore(database)
        await conversation_store.initialize()
        preferences = PreferenceStore(database, self.workspace_root, v5=True)
        try:
            await preferences.initialize()
        except PreferenceError:
            logger.info("本机加密不可用，已关闭偏好学习。")
        else:
            self.preference_store = preferences
            self.preferences = PreferenceService(
                preferences, self.registry, provider=self.provider, model=self.model,
                p2=True, p3=True, execution="e2",
            )
        if self.profile_store is not None:
            try:
                await self.profile_store.initialize()
            except ProfileError:
                logger.warning("Local personal profile unavailable")
                self.profile_store = None
        await self.connectors.initialize()
        evidence_store = SQLiteEvidenceStore(database)
        await evidence_store.initialize()
        summary_store = SQLiteConversationSummaryStore(database)
        await summary_store.initialize()
        trace_store = SQLiteTraceStore(database)
        await trace_store.initialize()
        checkpoint_store = SQLiteCheckpointStore(database)
        await checkpoint_store.initialize()
        rule_store = SQLitePermissionRuleStore(database)
        await rule_store.initialize()
        policy_engine = PermissionPolicyEngine(rule_store)

        approval_store = SQLiteApprovalStore(database)
        await approval_store.initialize()
        if self.desktop_approval:
            approval_gate: Any = DesktopApprovalGate(approval_store)
        else:
            approval_gate = ConsoleApprovalGate(
                rule_label_factory=describe_safe_rule,
            )

        from app.sandbox.windows import recover_orphaned_sessions

        await asyncio.to_thread(recover_orphaned_sessions)
        sandbox_supervisor = SandboxSupervisor(self.workspace_root)
        tool_registry = build_builtin_tool_registry(
            self.workspace_root,
            sandbox_supervisor=sandbox_supervisor,
        )
        reader = WebImageReader(
            self.registry,
            self.provider if self.vision.inherit_main else self.vision.provider.value,
            self.model if self.vision.inherit_main else self.vision.model,
            self.vision.inherit_main,
            self.vision.enabled and not self.needs_model_setup,
        )
        self.image_reader = reader
        tool_registry.get("http_request").image_reader = reader

        artifact_store = SQLiteArtifactStore(database)
        await artifact_store.initialize()
        artifact_service = ArtifactService(
            artifact_store,
            self.workspace_root,
            managed_dir=database.parent / "artifacts",
        )
        register_artifact_tools(tool_registry, artifact_service)

        task_store = FileTaskStore(self.tasks_dir, artifacts=artifact_service)
        await task_store.initialize()
        await self.mandates.initialize(
            tasks=task_store.dependencies
            if os.getenv("TASKMIND_DELIVERY_REVIEWS") != "0"
            else None
        )
        register_task_tools(tool_registry, task_store)
        register_history_tools(tool_registry, conversation_store)
        register_evidence_tools(tool_registry, evidence_store)
        evidence_recorder = EvidenceRecorder(
            evidence_store,
            attribution_resolver=TaskToolOutputAttributionResolver(task_store),
        )

        memory_embedding_settings = MemoryEmbeddingSettings()
        memory_embedding_adapter = build_embedding_adapter(
            memory_embedding_settings
        )
        self.memory_embedding_adapter = memory_embedding_adapter
        memory_manager = MemoryManager(
            memory_dir=self.memory_dir or DEFAULT_MEMORY_DIR,
            # Embedding 独立分层：可与主模型 Provider 不同；未配置时检索
            # 自动降级 FTS5，投影失败回退 Legacy INDEX 注入。相似度阈值
            # 随 Embedding 模型分布校准（bge-m3 实测无关约 0.33-0.38）。
            embedding=memory_embedding_adapter,
            min_vector_similarity=memory_embedding_settings.min_similarity,
        )
        await memory_manager.initialize()
        register_memory_tools(tool_registry, memory_manager)

        skill_store = SkillStore(
            user_dir=self.skills_user_dir or DEFAULT_USER_SKILLS_DIR,
            project_dir=self.skills_project_dir or DEFAULT_PROJECT_SKILLS_DIR,
        )
        await skill_store.initialize()
        if self._install_skill_presets:
            await install_presets(skill_store)
        register_skill_tools(tool_registry, skill_store)
        skill_settings = SkillSettings()
        skill_context_provider = SkillContextProvider(
            max_tokens=skill_settings.skill_context_max_tokens,
            max_active=skill_settings.skill_max_active,
            catalog_max_tokens=skill_settings.skill_catalog_max_tokens,
        )

        skill_learning_settings = (
            self._skill_learning_settings or SkillLearningSettings()
        )
        skill_candidate_store = SkillCandidateStore(
            skill_learning_settings.skill_learning_data_dir
        )
        await skill_candidate_store.initialize()
        skill_learning = SkillLearningService(
            task_store=task_store,
            trace_store=trace_store,
            skill_store=skill_store,
            candidate_store=skill_candidate_store,
            registry=self.registry,
            settings=skill_learning_settings,
            default_provider=self.provider,
            default_model=self.model,
        )
        register_skill_learning_tools(
            tool_registry,
            skill_candidate_store,
            skill_store,
        )

        # Computer Runtime 可注入真实 Windows 实现或测试 Fake；未注入则不注册，
        # 普通 CLI / Host 现有功能完全不受影响。
        computer_lease: ComputerLeaseManager | None = None
        computer_session: ComputerSessionManager | None = None
        computer_hooks = ()
        if self._computer_runtime is not None:
            computer_session = ComputerSessionManager()
            set_session_manager = getattr(
                self._computer_runtime, "set_session_manager", None
            )
            if callable(set_session_manager):
                set_session_manager(computer_session)
            begin_session = getattr(
                self._computer_runtime, "begin_session_rpc", None
            )
            computer_lease = ComputerLeaseManager(
                database.parent / "computer" / "machine.lock"
            )
            computer_hooks = (
                ComputerLeaseHook(
                    computer_lease,
                    computer_session,
                    session_starter=(
                        begin_session if callable(begin_session) else None
                    ),
                ),
            )
            register_computer_tools(tool_registry, self._computer_runtime)
            self.computer_runtime = self._computer_runtime
            # 真实 ComputerHelperRuntime 才有显式 start / close；
            # FakeComputerRuntime 没有 start，用 getattr 探测，不影响现有路径。
            start_runtime = getattr(self._computer_runtime, "start", None)
            if callable(start_runtime):
                await start_runtime()

        _mark_deferred_tools(tool_registry, _DEFERRED_TOOL_NAMES)

        reflection_config = self._memory_reflection_config or MemoryReflectionConfig()
        memory_reflector = PostRunMemoryReflector(
            self.registry,
            config=reflection_config,
            default_provider=self.provider,
            default_model=self.model,
        )
        if os.getenv("TASKMIND_FUSION_MEMORY") == "1":
            from app.memory.fusion import FusionMemory
            from app.memory.ledger import FactLedger

            memory_manager.fusion = FusionMemory(
                FactLedger(memory_manager.memory_dir, str(self.workspace_root)),
                self.registry,
                provider=memory_reflector.provider_hint,
                model=memory_reflector.model_hint,
                embedding=memory_embedding_adapter,
                minimum=memory_embedding_settings.min_similarity,
            )
            await memory_manager.fusion.refresh()
        maintenance_config = (
            self._memory_maintenance_config or MemoryMaintenanceConfig()
        )
        memory_maintenance_reflector = MemoryMaintenanceReflector(
            self.registry,
            config=maintenance_config,
            default_provider=self.provider,
            default_model=self.model,
        )

        context_settings = ContextSettings()
        self.model_capabilities = build_model_capability_registry(
            context_settings=context_settings,
        )
        self.context_budget = (
            await asyncio.to_thread(
                DesktopContextBudget, self.database, context_settings
            )
            if self.desktop_approval else None
        )
        summary_config = self._context_summary_config or ContextSummaryModelConfig()
        context_summarizer = (
            ModelContextSummarizer(
                self.registry,
                provider=summary_config.provider or self.provider,
                model=summary_config.model or self.model,
                max_output_tokens=(
                    context_settings.context_summary_max_output_tokens
                ),
            )
            if summary_config.enabled
            else None
        )

        # MCP：配置缺失 / 损坏时不阻断启动（CLI 会检查 mcp_error 决定退出码）。
        mcp_manager: MCPClientManager | None = None
        mcp_statuses: tuple[Any, ...] = ()
        mcp_error: str | None = None
        try:
            mcp_settings = await self.mcp_config_store.load()
            mcp_manager = MCPClientManager(
                mcp_settings.servers,
                sandbox_supervisor=sandbox_supervisor,
                host_confirmed=self.mcp_config_store.host_confirmed,
            )
            mcp_statuses = await mcp_manager.start(tool_registry)
        except MCPConfigurationError as exc:
            mcp_error = f"{type(exc).__name__}: {exc}"
            logger.warning("MCP disabled: %s", mcp_error)
        # 管理查询只读取当前 Manager 快照，不启动 Server，也不暴露全部 MCP Schema。
        tool_registry.register(
            MCPStatusTool(mcp_manager, configuration_error=mcp_error)
        )

        scope = sha256(str(self.workspace_root).encode()).hexdigest()
        subagent_db = database.with_name(f"{database.name}.{scope}.subagents.sqlite3")
        subagents = Collaboration(
            subagent_db,
            self.registry,
            tool_registry,
            desktop=self.desktop_approval,
            provider=self.provider,
            model=self.model,
        )

        runtime = AgentRuntime(
            self.registry,
            tool_registry,
            provider=self.provider,
            model=self.model,
            system_prompt=self.system_prompt,
            max_steps=self.max_steps,
            max_tool_rounds=self.max_tool_rounds,
            max_output_tokens=self.max_output_tokens,
            approval_gate=approval_gate,
            policy_engine=policy_engine,
            rule_store=rule_store,
            context_manager=ContextManager(
                registry=self.model_capabilities,
                desktop_budget=self.context_budget,
                context_settings=context_settings,
                conversation_reducer=(
                    ConversationReducer(
                        context_summarizer,
                        keep_recent_conversation_blocks=(
                            context_settings.context_keep_recent_conversation_blocks
                        ),
                        keep_recent_tool_rounds=(
                            context_settings.context_keep_recent_tool_rounds
                        ),
                        # 大折叠保护：强制压缩（128K 级跨度）时放宽摘要输出上限。
                        large_fold_span_tokens=(
                            context_settings.context_large_fold_span_tokens
                        ),
                        large_fold_max_output_tokens=(
                            context_settings.context_summary_max_output_tokens_large_fold
                        ),
                    )
                    if context_summarizer is not None
                    else None
                ),
            ),
            task_context_provider=TaskContextProvider(task_store),
            tool_output_recorder=evidence_recorder,
            checkpoint_store=checkpoint_store,
            memory_manager=memory_manager,
            memory_reflector=memory_reflector,
            memory_maintenance_reflector=memory_maintenance_reflector,
            skill_store=skill_store,
            skill_context_provider=skill_context_provider,
            mcp_lookup=lambda: available_mcp_tools(
                self.mcp_config_store, mcp_manager, tool_registry,
            ),
            tool_hooks=computer_hooks,
            post_run_submit=self.post_run_processor.submit,
            run_budget_config=self._run_budget_config,
        )

        run_store = SQLiteRunStore(database)
        # Run 终态 finalizer 顺序：先 end ComputerSession（清 target/snapshot + 通知
        # helper 清 Native 状态），再 release Machine Lease。
        run_finalizers: list[object] = []
        if computer_session is not None:
            end_session = getattr(self._computer_runtime, "end_session", None)
            if callable(end_session):
                run_finalizers.append(end_session)
        if computer_lease is not None:
            run_finalizers.append(computer_lease.release)

        async def cancel_children(run_id: str) -> None:
            worker = subagents.current
            if worker is None:
                return
            run = await run_store.get(run_id)
            if run is not None and run.status in (
                RunStatus.CANCELLED,
                RunStatus.INTERRUPTED,
            ):
                await worker.cancel_parent(run_id)

        run_finalizers.append(cancel_children)
        run_manager = RunManager(
            run_store,
            checkpoint_store,
            runtime,
            approval_store=approval_store,
            run_finalizers=tuple(run_finalizers),
            database_owner=self._database_owner,
        )
        # 启动 reconciliation（Run + Checkpoint 统一处理）。
        reconciled_runs = await run_manager.initialize()
        await conversation_store.reconcile_inputs()
        # 孤儿审批：Host 启动后，没有对应活跃 Run（非终态）的 PENDING approval
        # 统一置为 CANCELLED（无人等待，也不应再显示为 pending）。
        await approval_store.reconcile_orphans(await run_store.active_run_ids())

        conversation_operations = ConversationOperationCoordinator()
        conversation_service = ConversationService(
            conversation_store,
            run_manager,
            trace_store,
            summary_store=summary_store,
            shared_event_handler=self.shared_event_handler,
            operation_coordinator=conversation_operations,
            decision_policy="d4" if self.preferences else "off",
        )

        automation_store = SQLiteAutomationStore(database)
        automation_scheduler = AutomationScheduler(
            automation_store,
            conversation_service,
            database_owner=self._database_owner,
        )
        register_automation_tools(tool_registry, automation_scheduler)
        await subagents.start()
        try:
            await self.mandates.start()
            await automation_scheduler.start()
        except BaseException:
            await automation_scheduler.shutdown()
            await self.mandates.stop()
            await subagents.close()
            raise

        conversation_lifecycle = ConversationLifecycleService(
            conversation_store,
            conversation_operations,
            run_manager,
            run_store,
            checkpoint_store,
            trace_store,
            evidence_store,
            approval_store,
            artifact_service,
            task_store,
            rule_store,
            automation_scheduler,
            self.post_run_processor,
            purge_subagents=subagents.purge,
            purge_preferences=(
                self.preference_store.delete_conversation
                if self.preference_store else None
            ),
            screenshot_dir=getattr(
                self._computer_runtime,
                "screenshot_dir",
                None,
            ),
        )

        # 挂到 self，供 CLI / Server 读取。
        self.conversation_store = conversation_store
        self.summary_store = summary_store
        self.evidence_store = evidence_store
        self.trace_store = trace_store
        self.checkpoint_store = checkpoint_store
        self.rule_store = rule_store
        self.policy_engine = policy_engine
        self.approval_store = approval_store
        self.approval_gate = approval_gate
        self.desktop_approval_gate = (
            approval_gate if isinstance(approval_gate, DesktopApprovalGate) else None
        )
        self.artifact_store = artifact_store
        self.artifact_service = artifact_service
        self.tool_registry = tool_registry
        self.subagents = subagents
        self.task_store = task_store
        self.memory_manager = memory_manager
        self.skill_store = skill_store
        self.skill_context_provider = skill_context_provider
        self.skill_learning = skill_learning
        self.memory_reflector = memory_reflector
        self.memory_maintenance_reflector = memory_maintenance_reflector
        self.memory_reflection_enabled = reflection_config.enabled
        self.memory_maintenance_enabled = maintenance_config.enabled
        self.context_summarizer = context_summarizer
        self.active_model_roles = {
            "vision": {
                "enabled": reader.enabled,
                "provider": reader.provider,
                "model": reader.model,
            },
            "main": {
                "enabled": not self.needs_model_setup,
                "provider": self.provider,
                "model": self.model,
            },
            "summary": {
                "enabled": summary_config.enabled,
                "provider": summary_config.provider or self.provider,
                "model": summary_config.model or self.model,
            },
            "reflection": {
                "enabled": reflection_config.enabled,
                "provider": memory_reflector.provider_hint,
                "model": memory_reflector.model_hint,
            },
            "maintenance": {
                "enabled": maintenance_config.enabled,
                "provider": memory_maintenance_reflector.provider_hint,
                "model": memory_maintenance_reflector.model_hint,
            },
        }
        self.mcp_manager = mcp_manager
        self.mcp_statuses = mcp_statuses
        self.mcp_error = mcp_error
        self.computer_lease = computer_lease
        self.computer_session = computer_session
        self.runtime = runtime
        self.run_store = run_store
        self.run_manager = run_manager
        self.conversation_service = conversation_service
        self.conversation_lifecycle = conversation_lifecycle
        self.automation_store = automation_store
        self.automation_scheduler = automation_scheduler
        self.reconciled_runs = reconciled_runs

        self._started = True

    async def close(self) -> None:
        """优雅关闭 Post-Run / Scheduler / MCP / Computer / 模型适配器（幂等）。"""

        # 调用者断开或被取消时，已经开始的关停步骤仍由宿主负责完成。
        if self._shutdown_task is None or self._shutdown_task.done():
            self._shutdown_task = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._shutdown_task)

    async def _shutdown(self) -> None:
        async with self._lifecycle_lock:
            if not self._started:
                return
            manager = self.run_manager
            assert manager is not None and self.automation_scheduler is not None
            # 拒绝新运行，等已经通过入口、尚在落库的运行登记到活动集合。
            await manager.stop_accepting()
            stopped = await asyncio.gather(
                self.automation_scheduler.shutdown(),
                self.mandates.stop(),
                return_exceptions=True,
            )

            async def drain(run_id: str) -> None:
                await manager.interrupt(run_id)
                await manager.wait(run_id)

            drained = await asyncio.gather(
                *(drain(rid) for rid in manager.active_run_ids),
                return_exceptions=True,
            )
            if self.conversation_service is not None:
                await self.conversation_service.inboxes.close()
            # 入口未能关闭或仍有人在写库时保留执行权，下一次 close 可重试。
            for result in stopped:
                if isinstance(result, BaseException):
                    raise result
            if manager.active_run_ids:
                raise RuntimeError("仍有运行未结束，请重试关闭")
            try:
                await self._close_owned()
            finally:
                self._started = False
                self._database_owner.release()
            for result in drained:
                if isinstance(result, BaseException):
                    raise result

    async def _close_owned(self) -> None:
        # 先 drain post-run 后台任务（可能仍在用模型 registry / memory store），
        # 避免 event loop 关闭时遗留 pending task；有界等待，超时后 cancel。
        await self.post_run_processor.close()
        if self.preferences is not None:
            await self.preferences.close()
        self.connectors.close()
        if self.subagents is not None:
            await self.subagents.close()
            self.subagents = None
        if self.mcp_manager is not None and self.tool_registry is not None:
            await self.mcp_manager.close(self.tool_registry)
        if self.computer_lease is not None:
            self.computer_lease.close()
        if self.computer_session is not None:
            self.computer_session.close()
        if self.computer_runtime is not None:
            # 只在确实注入真实 ComputerHelperRuntime（有 close）时关闭 helper。
            close_runtime = getattr(self.computer_runtime, "close", None)
            if callable(close_runtime):
                await close_runtime()
        if self.memory_manager is not None:
            await self.memory_manager.close()
        if self.memory_embedding_adapter is not None:
            await self.memory_embedding_adapter.close()
            self.memory_embedding_adapter = None
        await self.registry.close()
