"""Application wiring helpers for the aiix prototype."""

from __future__ import annotations

import json
from copy import deepcopy
from uuid import uuid4
import os
from dataclasses import dataclass
from pathlib import Path

from typing import TYPE_CHECKING, Any, Callable

from aiix.config.agent_areas import AgentAreaRegistry
from aiix.config.context_settings import ContextLimitSettings
from aiix.modules.contracts import MemoryHost, MemoryHooks
from aiix.modules.memory_access import MemoryAccess
from aiix.config.models import ModelCatalog
from aiix.config.prompt_collection import PromptCollection
from aiix.config.session_config import (
    TOPIC_CONTEXT_ENGINE,
    SessionConfigManager,
)
from aiix.config.topic_context import TopicContextSettings
from aiix.modules.manager import ModuleManager, ModuleToolConfirmationPolicy
from aiix.domain.models import SessionRecord
from aiix.orchestration.session_service import SessionService
from aiix.orchestration.topic_service import TopicService
from aiix.orchestration.turn_helpers import (
    _main_agent,
    _session_updated_payload,
    _should_run_initial_triage,
)
from aiix.runtime.runtime_registry import RuntimeReconciliationReport
from aiix.storage.base import RuntimeRepository
from aiix.orchestration.workspace import default_core_config
from aiix.runtime.agent import AgentRuntime
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.context_compaction import ContextCompactor
from aiix.runtime.anthropic_gateway import AnthropicModelGateway
from aiix.runtime.delegate_tool import build_delegate_tool
from aiix.runtime.iteration_limit import (
    REQUEST_MORE_ITERATIONS_DEFINITION,
    execute_request_more_iterations,
)
from aiix.runtime.internet_access import (
    ARTIFACT_READ_DEFINITION,
    WEB_FETCH_DEFINITION,
    WEB_SEARCH_DEFINITION,
    InternetAccessPolicy,
    InternetAccessService,
    build_internet_tool_registry,
)
from aiix.runtime.mock_gateway import MockModelGateway
from aiix.runtime.model_gateway import (
    ModelGateway,
    OpenAIChatCompletionModelGateway,
    OpenAIResponseModelGateway,
    RoutingModelGateway,
)
from aiix.runtime.subagent import SubagentService
from aiix.runtime.topic_agent import TopicAgentRuntime
from aiix.runtime.topic_classifier import (
    TopicClassifier,
    TopicSubdivider,
    TopicSummarizer,
)
from aiix.runtime.topic_context import TopicContextComposer
from aiix.runtime.topic_tools import build_topic_tools
from aiix.runtime.guide_tool import AIIX_GUIDE_DEFINITION, execute_aiix_guide
from aiix.runtime.tool_gateway import ToolGateway
from aiix.runtime.tool_policy import ShellCommandPolicy
from aiix.runtime.tool_registry import ToolRegistry
from aiix.runtime.runtime_registry import RuntimeRegistry
from aiix.runtime.runtime_retention import (
    RuntimeRetentionManager,
    RuntimeRetentionPolicy,
)
from aiix.runtime.org_cost import OrgCostService
from aiix.runtime.runtime_scheduler import RuntimeScheduler, RuntimeSchedulerLimits
from aiix.runtime.shell_execution import ShellJobManager
from aiix.runtime.triage import AgentTriageService
from aiix.runtime.shell_tool import build_default_tool_registry
from aiix.security.secret_store import InMemorySecretStore
from aiix.storage.filesystem import FilesystemStorageProvider

if TYPE_CHECKING:
    from aiix.orchestration.event_bus import EventBus
    from aiix.orchestration.orchestrator import Orchestrator


@dataclass(slots=True)
class ApplicationContext:
    """Hold the shared application services used by the prototype."""

    storage: FilesystemStorageProvider
    secret_store: InMemorySecretStore
    config_manager: SessionConfigManager
    session_service: SessionService
    model_gateway: ModelGateway
    triage_service: AgentTriageService
    subagent_service: SubagentService
    topic_service: TopicService
    # Widened from `Callable[[], AgentRuntime]` so the engine can be selected per
    # session: the runtime *kind* stays `agent`, only the engine class differs.
    main_agent_runtime_factory: Callable[[SessionRecord], AgentRuntime]
    agent_tool_registries: tuple[ToolRegistry, ...]
    # The two rosters an agent's model is actually shown, before the working
    # area's tool groups narrow them. Named because which one an agent gets is a
    # property of its audience, not of a tuple position.
    main_tool_registry: ToolRegistry
    subagent_tool_registry: ToolRegistry
    # Resolves an agent area to its prompt and tool groups.
    area_registry: AgentAreaRegistry
    # The registry the orchestrator executes tools from (shell + delegate). The
    # major runtime advertises these same definitions to its model; execution is
    # routed here through the tool gateway.
    exec_tool_registry: ToolRegistry
    runtime_registry: RuntimeRegistry
    runtime_scheduler: RuntimeScheduler
    runtime_retention: RuntimeRetentionManager
    shell_execution: ShellJobManager
    internet_access: InternetAccessService
    internet_tool_registry: ToolRegistry
    module_manager: ModuleManager
    # Reads provider organization spend with admin keys for `request.cost.today`.
    org_cost: OrgCostService
    # How one agent turn runs. None in a composition with no outbound route, which is
    # what a read-only diagnostic build is: it can read state but cannot run a turn.
    agent_turn_executor: Any | None = None

    def stop(self) -> None:
        """Stop workspace-bound units in dependency order."""

        self.runtime_retention.stop()
        self.runtime_registry.stop_all("application context stopped")
        self.module_manager.stop()
        for registry in self.agent_tool_registries:
            registry.stop()
        self.exec_tool_registry.stop()
        self.internet_tool_registry.stop()
        stop_gateway = getattr(self.model_gateway, "stop", None)
        if callable(stop_gateway):
            stop_gateway()
        self.storage.stop()

    def start(self) -> None:
        """Start or restart workspace-bound units in dependency order."""

        self.storage.start()
        start_gateway = getattr(self.model_gateway, "start", None)
        if callable(start_gateway):
            start_gateway()
        self.module_manager.start()
        self.exec_tool_registry.start()
        self.internet_tool_registry.start()
        for registry in self.agent_tool_registries:
            registry.start()
        self.runtime_retention.start()


def build_application(
    data_root: Path | None = None,
    model_gateway: ModelGateway | None = None,
    *,
    tool_gateway: "ToolGateway",
    agent_defaults: dict | None = None,
    engine_defaults: dict | None = None,
    context_defaults: dict | None = None,
    model_defaults: dict | None = None,
    shell_defaults: dict | None = None,
    internet_defaults: dict | None = None,
    runtime_defaults: dict | None = None,
    modules_config: dict | None = None,
    official_modules_root: Path | None = None,
    external_modules_root: Path | None = None,
    conduit_factory: "Callable[[str], object] | None" = None,
    event_publisher: "Callable[[object], None] | None" = None,
    memory_path: Path | None = None,
) -> ApplicationContext:
    """Create the default application wiring for the local prototype.

    A `model_gateway` override may be supplied so tests can inject a recording or
    custom gateway while keeping the rest of the wiring identical to production.

    `tool_gateway` is mandatory: runtimes may advertise tools, but all execution
    must be routed through the owner supplied by the caller. The normal
    application path supplies the orchestrator's runtime gateway.

    `conduit_factory` mints each runtime's port conduit, bound to its id. Omit it and
    runtimes hold none, which suits a read-only build that never routes anything.

    `memory_path` selects the memory file shared by every session; omit it for the
    workspace's own `memory.json`.

    Building an application never recovers runtimes. Recovery *writes* — it marks
    runtimes it cannot account for as lost and reports that loss to their parents — so
    a diagnostic that builds a throwaway application over a live workspace must not
    trigger it. It is the Orchestrator that recovers, once, at workspace init, because
    that is the only composition that owns runtimes in the first place.
    """

    env_data_root = os.getenv("AIIX_DATA_ROOT")
    if data_root is not None:
        resolved_data_root = data_root
    elif env_data_root:
        resolved_data_root = Path(env_data_root)
    else:
        resolved_data_root = Path.cwd() / "data"
    storage = FilesystemStorageProvider(resolved_data_root)
    secret_store = InMemorySecretStore()
    prompt_collection = PromptCollection()
    area_registry = AgentAreaRegistry(prompt_collection=prompt_collection)
    bundled_core = default_core_config()
    resolved_shell_defaults = (
        shell_defaults
        if isinstance(shell_defaults, dict)
        else bundled_core.get("shell", {})
    )
    if not isinstance(resolved_shell_defaults, dict):
        resolved_shell_defaults = {}
    resolved_runtime_defaults = (
        runtime_defaults
        if isinstance(runtime_defaults, dict)
        else bundled_core.get("runtime", {})
    )
    if not isinstance(resolved_runtime_defaults, dict):
        resolved_runtime_defaults = {}
    resolved_internet_defaults = (
        internet_defaults
        if isinstance(internet_defaults, dict)
        else bundled_core.get("internet", {})
    )
    if not isinstance(resolved_internet_defaults, dict):
        resolved_internet_defaults = {}
    internet_policy = InternetAccessPolicy.from_dict(resolved_internet_defaults)
    resolved_model_defaults = (
        model_defaults
        if model_defaults is not None
        else bundled_core.get("models", {})
    )
    model_catalog = ModelCatalog(
        resolved_model_defaults if isinstance(resolved_model_defaults, dict) else {}
    )
    config_manager = SessionConfigManager(
        secret_store,
        area_registry=area_registry,
        agent_defaults=agent_defaults,
        model_catalog=model_catalog,
    )
    session_service = SessionService(
        storage=storage,
        config_manager=config_manager,
        workspace=str(resolved_data_root),
    )
    resolved_engine_defaults = (
        engine_defaults
        if isinstance(engine_defaults, dict)
        else bundled_core.get("engine", {})
    )
    if not isinstance(resolved_engine_defaults, dict):
        resolved_engine_defaults = {}
    topic_settings = TopicContextSettings.from_dict(
        resolved_engine_defaults.get(TOPIC_CONTEXT_ENGINE)
    )
    topic_service = TopicService(session_service, topic_settings)
    context_compactor = ContextCompactor(
        ContextLimitSettings.from_dict(
            context_defaults if isinstance(context_defaults, dict) else bundled_core.get("context")
        )
    )
    scheduler_values = dict(resolved_runtime_defaults)
    scheduler_values["max_internet_operations_per_session"] = (
        internet_policy.max_parallel_requests_per_session
    )
    scheduler_values["max_internet_operations_per_origin"] = (
        internet_policy.max_parallel_requests_per_origin
    )
    runtime_scheduler = RuntimeScheduler(RuntimeSchedulerLimits.from_dict(scheduler_values))
    runtime_registry = RuntimeRegistry(
        storage.runtimes,
        storage.layout.temp_artifact_root,
        scheduler=runtime_scheduler,
        conduit_factory=conduit_factory,
    )
    module_manager = ModuleManager(
        workspace_root=resolved_data_root,
        config=modules_config if modules_config is not None else bundled_core.get('modules'),
        runtime_registry=runtime_registry,
        official_root=official_modules_root,
        external_root=external_modules_root,
        event_publisher=event_publisher,
    )
    module_manager.load_enabled()
    capability = module_manager.memory
    if memory_path is not None and (capability is None or not capability.accepts_path):
        raise ValueError("--load_memory requires an enabled memory module that accepts a path.")
    # Module areas join the catalog before anything reads it: the delegate schema,
    # triage, and session config all resolve areas through this one registry.
    area_registry.register_module_areas(module_manager.agent_areas())
    shell_execution = ShellJobManager(
        storage.layout.temp_artifact_root,
        storage.layout.iter_temp_artifact_roots,
        runtime_registry,
        monitor_dir=storage.layout.monitor_dir,
        notice_expiry_days=_positive_float(
            resolved_shell_defaults.get("notice_expiry_days"),
            10.0,
        ),
        monitor_interval_seconds=_positive_float(
            resolved_shell_defaults.get("monitor_interval_seconds"),
            0.1,
        ),
        heartbeat_interval_seconds=_positive_float(
            resolved_shell_defaults.get("heartbeat_interval_seconds"),
            1.0,
        ),
        stale_after_seconds=_positive_float(
            resolved_shell_defaults.get("stale_after_seconds"),
            10.0,
        ),
        result_tail_bytes=_positive_int(
            resolved_shell_defaults.get("result_tail_bytes"),
            32768,
        ),
        default_max_runtime_seconds=_optional_positive_float(
            resolved_shell_defaults.get("default_max_runtime_seconds")
        ),
        cancel_grace_seconds=_positive_float(
            resolved_shell_defaults.get("cancel_grace_seconds"),
            5.0,
        ),
    )
    module_manager.bind_shell_job_status(
        lambda signature: _shell_job_status(shell_execution, signature)
    )
    internet_access = InternetAccessService(
        storage.layout.temp_artifact_root,
        secret_store,
        internet_policy,
        runtime_registry.artifact_guard,
    )
    internet_tool_registry = build_internet_tool_registry(internet_access)
    retention_values = resolved_runtime_defaults.get("retention", {})
    runtime_retention = RuntimeRetentionManager(
        storage.runtimes,
        storage.layout.iter_temp_artifact_roots,
        RuntimeRetentionPolicy.from_dict(
            retention_values if isinstance(retention_values, dict) else None
        ),
        protected_runtime_ids=runtime_registry.protected_runtime_ids,
        protected_artifact_paths=runtime_registry.protected_artifact_paths,
        artifact_guard=runtime_registry.artifact_guard,
    )
    runtime_registry.subscribe(
        lambda snapshot: (
            runtime_retention.request_cleanup()
            if snapshot.status == "lost"
            else None
        )
    )
    # No pass here: the janitor's first pass runs after its initial delay, off the
    # startup path.
    runtime_retention.start()
    if model_gateway is not None:
        resolved_model_gateway: ModelGateway = model_gateway
    elif os.getenv("AIIX_MODEL_BACKEND") == "mock":
        resolved_model_gateway = MockModelGateway()
    else:
        openai_chat_completion_gateway = OpenAIChatCompletionModelGateway(
            secret_store=secret_store
        )
        openai_response_gateway = OpenAIResponseModelGateway(secret_store=secret_store)
        anthropic_gateway = AnthropicModelGateway(secret_store=secret_store)
        default_model = str(
            (agent_defaults or bundled_core.get("agent", {})).get("model", "gpt-4.1-mini")
        )
        resolved_model_gateway = RoutingModelGateway(
            catalog=model_catalog,
            adapters={
                "openai_chat_completion": openai_chat_completion_gateway,
                "openai_response": openai_response_gateway,
                "anthropic": anthropic_gateway,
            },
            default_model=default_model,
        )
    triage_service = AgentTriageService(
        model_gateway=resolved_model_gateway,
        area_registry=area_registry,
        prompt_collection=prompt_collection,
    )

    # One shell policy is shared by the major runtime and the subagent runtime so
    # read-only commands execute directly in both contexts.
    # Module tools may ask the user first; the module decides per call and the
    # wrapper hands every other call to the shell policy.
    shell_policy = ModuleToolConfirmationPolicy(
        ShellCommandPolicy(
            confirm_side_effecting=bool(
                resolved_shell_defaults.get("confirm_side_effecting", False)
            )
        ),
        module_manager,
        lambda session_id: session_service.get_session(session_id).workspace,
    )

    # The subagent reuses a full AgentRuntime with shell and structured patch
    # tools filtered by area. Children have no delegate or memory tools.
    subagent_tool_registry = build_default_tool_registry(
        include_yield_control=True,
        shell_execution=shell_execution
    )
    for definition, handler in (
        (WEB_SEARCH_DEFINITION, internet_access.web_search),
        (WEB_FETCH_DEFINITION, internet_access.web_fetch),
        (ARTIFACT_READ_DEFINITION, internet_access.artifact_read),
    ):
        subagent_tool_registry.register(definition, handler)
    def build_subagent_runtime() -> AgentRuntime:
        """Create an engine owned by one one-shot Subagent Runtime."""

        return AgentRuntime(
            session_service=session_service,
            model_gateway=resolved_model_gateway,
            tool_registry=subagent_tool_registry,
            context_engineer=AgenticContextEngineer(
                prompt_collection=prompt_collection,
                area_registry=area_registry,

                module_manager=module_manager,
            ),

            tool_call_policy=shell_policy,
            tool_gateway=tool_gateway,
            area_registry=area_registry,
            model_catalog=model_catalog,
            context_compactor=context_compactor,
        )

    subagent_service = SubagentService(
        runtime_factory=build_subagent_runtime,
        session_service=session_service,
        area_registry=area_registry,
        runtime_registry=runtime_registry,
        area_hooks=module_manager,
    )

    # The execution registry is a superset because it handles inverted calls for
    # both runtimes. The major agent advertises only shell + delegation; the
    # coding subagent additionally advertises apply_patch.
    exec_tool_registry = build_default_tool_registry(
        include_yield_control=True,
        shell_execution=shell_execution,
    )
    delegate_definition, delegate_handler = build_delegate_tool(subagent_service)
    exec_tool_registry.register(delegate_definition, delegate_handler)
    main_tool_registry = build_default_tool_registry(
        include_apply_patch=False,
        include_shell_command=False,
        shell_execution=shell_execution,
    )
    main_tool_registry.register(delegate_definition, delegate_handler)
    # The budget request at the iteration limit. Every agent may ask; the loop
    # offers it only in its self-check inference.
    for registry in (main_tool_registry, exec_tool_registry, subagent_tool_registry):
        registry.register(
            REQUEST_MORE_ITERATIONS_DEFINITION, execute_request_more_iterations
        )
    for definition, handler in build_topic_tools(topic_service):
        main_tool_registry.register(definition, handler)
        exec_tool_registry.register(definition, handler)
    # AIIX's own guide is for the main agent, which answers the user about AIIX and
    # changes its configuration; subagents work on a delegated task instead.
    def guide(arguments, context):
        return execute_aiix_guide(arguments, context, memory_guide=module_manager.memory_hooks.guide)

    main_tool_registry.register(AIIX_GUIDE_DEFINITION, guide)
    exec_tool_registry.register(AIIX_GUIDE_DEFINITION, guide)
    main_tool_call_policy = shell_policy
    if capability:
        def attach(session_id, runtime_id, topic_id, key, data):
            def change(graph, session):
                node = graph.topic(topic_id) if topic_id else graph.focus_node()
                if node is not None:
                    owned = node.attachments.modules.setdefault(capability.module_id, {})
                    owned.setdefault("version", 1)
                    owned[key] = data
            session_service.mutate_context_graph(session_id, change, runtime_id)

        def read_attachment(sid, topic_id, key):
            graph = session_service.get_context_graph(sid)
            node = graph.topic(topic_id) if graph else None
            if node:
                return deepcopy(node.attachments.modules.get(capability.module_id, {}).get(key))
            return None

        from dataclasses import replace
        access = MemoryAccess(shell_policy, session_service)
        hooks = capability.activate(MemoryHost(
            path=memory_path,
            complete=lambda **kwargs: resolved_model_gateway.complete_for_session(**kwargs),
            config=session_service.get_agent_config,
            transcript=access.transcript,
            metadata=session_service.update_session_metadata,
            thread=topic_service.thread_records,
            is_topic=topic_service.is_topic_session,
            read_attachment=read_attachment,
            attach=attach,
            summarize=TopicSummarizer(
                resolved_model_gateway, topic_settings, prompt_collection
            ).summarize,
        ))
        if not isinstance(hooks, MemoryHooks):
            raise TypeError("Memory module must return MemoryHooks.")
        # Give the module bounded input history and a snapshot at session
        # boundaries. It has no unrestricted session lookup.
        if hooks.input_applied and not getattr(resolved_model_gateway, "replaying_inputs", False):
            on_input = hooks.input_applied

            def apply_input(sid, info_id, text):
                session = session_service.get_session(sid)
                graph = session.main_context_graph()
                focus = graph.focus_node() if graph else None
                if focus and info_id in focus.attachments.modules.get(capability.module_id, {}):
                    return
                history = session.agents[session.main_runtime_id].messages
                recent = tuple(m.content[:600] for m in history[-7:]
                               if m.kind == "message" and m.origin in ("user", "agent")
                               and m.sys.info_id != info_id)
                attachments = focus.attachments.modules.get(capability.module_id, {}) if focus else {}
                note = on_input(sid, info_id, text, recent, dict(attachments))
                if isinstance(note, str) and note.strip():
                    attach(sid, None, None, info_id, note[:8192])
                elif isinstance(note, dict) and hooks.project_note:
                    encoded = json.dumps(note, allow_nan=False, ensure_ascii=False)
                    if len(encoded) <= 16384:
                        attach(sid, None, None, info_id, json.loads(encoded))

            module_manager.apply_memory_input = apply_input
        if hooks.session_end:
            on_end = hooks.session_end
            module_manager.session_ending = lambda sid: on_end(session_service.get_session(sid))
        module_manager.memory_hooks = hooks
        if hooks.parse_fold:
            topic_service.fold_keys = frozenset(hooks.fold_schema)

            def prepare_extension(sid, fields):
                if not session_service.get_agent_config(sid).get("enable_memory", True):
                    return None
                replay = fields.get("_fold_extensions")
                if isinstance(replay, dict):
                    fields = replay.get(capability.module_id, {})
                if not isinstance(fields, dict):
                    return None
                selected = {k: fields[k] for k in topic_service.fold_keys if k in fields}
                data = module_manager.memory_event("parse_fold", selected, default={})
                if not isinstance(data, dict) or not data:
                    return None
                try:
                    clean = json.loads(json.dumps(data, allow_nan=False))
                except (ValueError, TypeError, RecursionError):
                    return None
                return capability.module_id, "fold:" + uuid4().hex, clean

            topic_service.prepare_extension = prepare_extension
        if hooks.topic_fold:
            def folded(event):
                if session_service.get_agent_config(event.session_id).get("enable_memory", True):
                    module_manager.memory_event("topic_fold", event)
            topic_service.set_fold_listener(folded)
        if hooks.tools:
            access.resolve = hooks.transcript_target
            main_tool_call_policy = access
            bound = ToolRegistry()
            module_manager.memory_access = access
            for definition in hooks.tools.list_definitions():
                name = definition.name
                if name not in {"memory_register", "memory_search", "recall_context"} and not name.startswith(capability.module_id + "_"):
                    raise ValueError(f"Memory tool outside module namespace: {name}")
                resolved = replace(definition, tool_group="memory", direct_callable=False,
                                   runtime_kind=capability.runtime_kind)

                def execute(arguments, context, name=name):
                    return access.execute(hooks.tools, name, arguments, context)

                bound.register(resolved, execute)
                main_tool_registry.register(resolved, execute)
            module_manager.memory_hooks = replace(hooks, tools=bound)
    module_manager.install_tool_contributions(
        main=main_tool_registry,
        subagent=subagent_tool_registry,
        execution=exec_tool_registry,
    )
    module_manager.start()

    def build_main_agent_runtime(session: SessionRecord) -> AgentRuntime:
        """Create the engine owned by one session-lifetime Agent Runtime.

        The runtime *kind* is `agent` either way; this only picks which engine
        class the wrapper hosts, which is the one thing topic mode changes.
        """

        shared = {
            "session_service": session_service,
            "model_gateway": resolved_model_gateway,
            "tool_registry": main_tool_registry,
            "context_engineer": AgenticContextEngineer(
                prompt_collection=prompt_collection,
                area_registry=area_registry,

                module_manager=module_manager,
            ),
            "tool_call_policy": main_tool_call_policy,
            "tool_gateway": tool_gateway,
            "area_registry": area_registry,
            "model_catalog": model_catalog,
            "context_compactor": context_compactor,
        }
        if SessionService.session_agent_engine(session) == TOPIC_CONTEXT_ENGINE:
            return TopicAgentRuntime(
                topic_service=topic_service,
                classifier=TopicClassifier(
                    resolved_model_gateway, topic_settings, prompt_collection
                ),
                summarizer=TopicSummarizer(
                    resolved_model_gateway, topic_settings, prompt_collection,
                    fold_prompt=module_manager.memory_hooks.fold_prompt,
                ),
                subdivider=TopicSubdivider(
                    resolved_model_gateway, topic_settings, prompt_collection
                ),
                composer=TopicContextComposer(topic_service, topic_settings),
                settings=topic_settings,
                **shared,
            )
        return AgentRuntime(**shared)

    # Turn execution belongs to the context, not the Orchestrator: an
    # `AgentRuntimeModule` is built with it, so whoever creates agent runtimes needs
    # one. Keeping it on the Orchestrator is what stopped startup recovery from
    # rehydrating session hosts, which runs at this layer.
    # One broker, held by the context. Two would silently break confirmation: the
    # turn's sink would wait on one while the frontend's reply resolved the other.
    agent_turn_executor = None
    if event_publisher is not None:
        from aiix.orchestration.agent_turn import AgentTurnExecutor

        def _agent_runtime_id_for(target_session_id: str) -> str | None:
            try:
                return session_service.get_session(target_session_id).main_runtime_id
            except Exception:  # noqa: BLE001
                return None

        agent_turn_executor = AgentTurnExecutor(
            session_service=session_service,
            triage_service=triage_service,
            runtime_registry=runtime_registry,
            publish=event_publisher,
            agent_runtime_id_for=_agent_runtime_id_for,
            should_run_initial_triage=_should_run_initial_triage,
            session_updated_payload=_session_updated_payload,
            main_agent=_main_agent,
            topic_service=topic_service,
        )

    return ApplicationContext(
        agent_turn_executor=agent_turn_executor,
        storage=storage,
        secret_store=secret_store,
        config_manager=config_manager,
        session_service=session_service,
        model_gateway=resolved_model_gateway,
        triage_service=triage_service,

        subagent_service=subagent_service,
        topic_service=topic_service,
        main_agent_runtime_factory=build_main_agent_runtime,
        agent_tool_registries=(main_tool_registry, subagent_tool_registry),
        main_tool_registry=main_tool_registry,
        subagent_tool_registry=subagent_tool_registry,
        area_registry=area_registry,
        exec_tool_registry=exec_tool_registry,
        runtime_registry=runtime_registry,
        runtime_scheduler=runtime_scheduler,
        runtime_retention=runtime_retention,
        shell_execution=shell_execution,
        internet_access=internet_access,
        internet_tool_registry=internet_tool_registry,
        module_manager=module_manager,
        org_cost=OrgCostService(secret_store),
    )


def build_orchestrator(
    model_gateway: ModelGateway | None = None,
    bus: "EventBus | None" = None,
    memory_path: Path | None = None,
) -> "tuple[Orchestrator, EventBus]":
    """Wire the in-process orchestration layer with full tool inversion.

    Creates (or reuses) the shared `EventBus` and returns an **uninitialized**
    orchestrator: its services are built only once a `request.workspace.init`
    establishes the workspace, so storage and config are always bound to a real
    workspace folder. Tool calls round-trip through the runtime-owned request
    controller via `RuntimeToolGateway`.

    `memory_path` is the memory file a frontend loaded with `--load_memory`; every
    workspace this orchestrator initializes shares it instead of its `memory.json`.
    """

    from aiix.orchestration.event_bus import EventBus
    from aiix.orchestration.orchestrator import (
        Orchestrator,
        RuntimeToolGateway,
    )

    shared_bus = bus or EventBus()
    orchestrator_holder: dict[str, Orchestrator] = {}

    def resolve_runtime(runtime_id: str):
        """Resolve a live runtime after workspace composition is established."""

        orchestrator = orchestrator_holder.get("orchestrator")
        context = orchestrator.context if orchestrator is not None else None
        return context.runtime_registry.get(runtime_id) if context is not None else None

    def for_runtime(runtime_id: str):
        """Bind the port conduit to one runtime, once the orchestrator owns routing."""

        orchestrator = orchestrator_holder.get("orchestrator")
        if orchestrator is None:
            return None
        return orchestrator.io.for_runtime(runtime_id)

    def publish_event(event) -> None:
        """Send one outbound event through the orchestrator's own route.

        Deferred through the holder for the same reason `for_runtime` is: the context
        is built by the orchestrator's own factory, so the orchestrator does not exist
        yet when this closure is made. Before it does there is no route at all — no
        frontend can have attached, so the event has no addressee — and dropping it is
        the honest answer rather than parking it somewhere nobody reads.
        """

        orchestrator = orchestrator_holder.get("orchestrator")
        if orchestrator is None:
            return
        orchestrator._publish(event)  # noqa: SLF001

    tool_gateway = RuntimeToolGateway(shared_bus, resolve_runtime)

    def context_factory(workspace, core_config: dict) -> ApplicationContext:
        """Build the services bound to one workspace and its `core` config."""

        agent_defaults = core_config.get("agent")
        engine_defaults = core_config.get("engine")
        model_defaults = core_config.get("models")
        shell_defaults = core_config.get("shell")
        internet_defaults = core_config.get("internet")
        runtime_defaults = core_config.get("runtime")
        modules_config = core_config.get("modules")
        if modules_config is not None and not isinstance(modules_config, dict):
            raise ValueError("core.modules must be an object.")
        return build_application(
            data_root=workspace.root,
            model_gateway=model_gateway,
            tool_gateway=tool_gateway,
            agent_defaults=agent_defaults if isinstance(agent_defaults, dict) else None,
            engine_defaults=(
                engine_defaults if isinstance(engine_defaults, dict) else None
            ),
            context_defaults=core_config.get("context"),
            model_defaults=model_defaults if isinstance(model_defaults, dict) else None,
            shell_defaults=shell_defaults if isinstance(shell_defaults, dict) else None,
            internet_defaults=(
                internet_defaults if isinstance(internet_defaults, dict) else None
            ),
            runtime_defaults=(
                runtime_defaults if isinstance(runtime_defaults, dict) else None
            ),
            modules_config=modules_config,
            conduit_factory=for_runtime,
            event_publisher=publish_event,
            memory_path=memory_path,
        )

    orchestrator = Orchestrator(context_factory, shared_bus)
    orchestrator_holder["orchestrator"] = orchestrator
    return orchestrator, shared_bus


def recover_startup_runtimes(
    *,
    runtime_registry: RuntimeRegistry,
    runtimes: "RuntimeRepository",
    session_service: SessionService,
) -> None:
    """Reconcile every runtime record left behind by a previous process, in order.

    1. **Reconcile the record list.** Every nonterminal record belongs to a dead
       process and becomes `lost`. This must happen before any runtime is created --
       `reconcile_startup` enforces that itself.
    2. **Record the reconciliation** so the session history shows what was repaired.
    3. **Report the losses** to the runtimes that were waiting on them, so an agent is
       not left holding a request that can never close.

    Durable shell jobs are not runtimes and are deliberately not recovered here.
    Their supervisors may outlive AIIX, but scanning every session's spools on every
    launch made startup cost grow with history. A session's jobs are recovered on
    request instead (`ShellJobManager.recover_session`, the `shell_job_recover`
    tool), when the user or the main agent sees a job whose completion never came.

    Session *hosts* are deliberately not rehydrated here. Recreating an agent runtime
    needs the orchestrator's turn executor, which does not exist at this layer, so the
    Orchestrator does it immediately after this returns -- and after, not before,
    because step 1 refuses to run once any runtime exists.
    """

    reconciliation = runtime_registry.reconcile_startup()
    session_service.record_runtime_reconciliation(reconciliation)
    _close_orphaned_background_work(reconciliation, runtimes, session_service)


def _close_orphaned_background_work(
    report: "RuntimeReconciliationReport",
    runtimes: "RuntimeRepository",
    session_service: SessionService,
) -> None:
    """Tell each parent agent about background work that did not survive the restart.

    A subagent runs in-process and never outlives its process; a shell job whose
    supervisor or artifacts are gone is equally unrecoverable. Either way the parent
    is left waiting on work that will never report, so it needs a final `lost`
    outcome.

    This *records* the loss without waking anyone. Waking here would fire an
    unsolicited inference for every affected session at application start, including
    sessions the user never opens. Writing straight to the transcript is safe at this
    point precisely because it is startup: no agent runtime exists yet, so the append
    cannot race a live turn. The agent sees it whenever that session next runs.

    The deterministic information ID makes repeated restarts idempotent.
    """

    for entry in report.entries:
        if entry.status != "lost" or entry.runtime_kind != "subagent":
            continue
        record = runtimes.load(entry.runtime_id)
        if record is None or not record.parent_runtime_id or not record.signature:
            continue
        payload = {
            "runtime_id": entry.runtime_id,
            "runtime_kind": entry.runtime_kind,
            "result": "lost",
            "content": (
                "Tracking of this background work was lost before it reported a "
                "result. Its outcome is unknown."
            ),
        }
        try:
            session_service.save_message_once(
                record.session_id,
                record.parent_runtime_id,
                info_id=f"info_lost_{entry.runtime_id}",
                role="user",
                origin="subagent" if entry.runtime_kind == "subagent" else "tool",
                content="Background work lost:\n"
                + json.dumps(payload, ensure_ascii=False, sort_keys=True),
            )
        except Exception:  # noqa: BLE001
            # A missing parent agent or a conflicting ID must not stop startup.
            continue


def _positive_float(value: object, default: float) -> float:
    """Return one validated positive configuration float."""

    try:
        resolved = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return resolved if resolved > 0 else default


def _positive_int(value: object, default: int) -> int:
    """Return one validated positive configuration integer."""

    try:
        resolved = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return resolved if resolved > 0 else default


def _optional_positive_float(value: object) -> float | None:
    """Return a positive optional duration or disable the limit."""

    if value is None:
        return None
    try:
        resolved = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return resolved if resolved > 0 else None


def _shell_job_status(shell_execution: "ShellJobManager", signature: str) -> str | None:
    """Return one shell job's durable status, or None when no such job exists."""

    from aiix.runtime.shell_job_store import ShellJobError

    try:
        return str(shell_execution.store.load_manifest(signature).get("status") or "")
    except ShellJobError:
        return None
