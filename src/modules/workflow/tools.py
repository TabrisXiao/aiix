"""Namespaced tool definitions and handlers for the workflow module."""

from __future__ import annotations

from typing import Any, Callable

from aiix.modules import ToolAudience
from aiix.orchestration.ports import PORT_ACCEPTED, build_package
from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

from .graph import WorkflowValidationError
from .runtime import WorkflowDriverRuntime
from .store import WorkflowConflictError, WorkflowNotFoundError, WorkflowStore


NODE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "node_id": {"type": "string"},
        "title": {"type": "string"},
        "objective": {"type": "string"},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        "depends_on": {"type": "array", "items": {"type": "string"}},
        "kind": {
            "type": "string",
            "enum": ["task", "verification", "human_gate"],
        },
        "rank": {"type": "integer"},
        "instructions": {"type": "string"},
    },
    "required": [
        "node_id",
        "title",
        "objective",
        "acceptance_criteria",
        "depends_on",
        "kind",
        "rank",
    ],
}

CREATE_PROPERTIES: dict[str, object] = {
    "title": {"type": "string"},
    "goal": {"type": "string"},
    "terminal_node_id": {"type": "string"},
    "nodes": {"type": "array", "items": NODE_SCHEMA},
    "advance_mode": {
        "type": "string",
        "enum": ["automatic", "review_each_node"],
    },
    "failure_policy": {"type": "string", "enum": ["pause", "continue"]},
}


class WorkflowTools:
    """Bind module-owned state to standard AIIX tool handlers."""

    def __init__(self, store: WorkflowStore, driver_kind: str) -> None:
        self.store = store
        self.driver_kind = driver_kind

    def register(self, registrar: Any) -> None:
        main_direct = {ToolAudience.MAIN_AGENT, ToolAudience.DIRECT}
        registrar.add_tool(
            ToolDefinition(
                name="workflow_create",
                description="Create and validate a durable workflow graph in draft state.",
                input_schema={
                    "type": "object",
                    "properties": CREATE_PROPERTIES,
                    "required": ["title", "goal", "terminal_node_id", "nodes"],
                },
                argument_defaults={
                    "advance_mode": self.store.default_advance_mode,
                    "failure_policy": "pause",
                },
                concurrency_class="workflow_state",
            ),
            self.create,
            audiences=main_direct,
        )
        registrar.add_tool(
            ToolDefinition(
                name="workflow_validate",
                description="Validate a workflow graph without saving it.",
                input_schema={
                    "type": "object",
                    "properties": CREATE_PROPERTIES,
                    "required": ["title", "goal", "terminal_node_id", "nodes"],
                },
                argument_defaults={
                    "advance_mode": self.store.default_advance_mode,
                    "failure_policy": "pause",
                },
                concurrency_class="parallel",
            ),
            self.validate,
            audiences=main_direct,
        )
        registrar.add_tool(
            ToolDefinition(
                name="workflow_get",
                description=(
                    "Inspect the active or named workflow, its graph, run state, or history."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "workflow_id": {"type": "string"},
                        "view": {
                            "type": "string",
                            "enum": ["summary", "full", "history", "list"],
                        },
                    },
                },
                argument_defaults={"view": "summary"},
                concurrency_class="parallel",
            ),
            self.get,
            audiences=main_direct,
        )
        registrar.add_tool(
            ToolDefinition(
                name="workflow_patch",
                description=(
                    "Atomically modify pending workflow nodes using a base revision and "
                    "typed operations. "
                    "Supported ops: add_node, update_node, remove_node, set_dependencies, "
                    "set_terminal, update_workflow."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "workflow_id": {"type": "string"},
                        "base_revision": {"type": "integer"},
                        "operations": {
                            "type": "array",
                            "items": {"type": "object"},
                        },
                    },
                    "required": ["workflow_id", "base_revision", "operations"],
                },
                concurrency_class="workflow_state",
            ),
            self.patch,
            audiences=main_direct,
        )
        for name, description, handler in (
            ("workflow_start", "Start a draft workflow with a serial driver.", self.start),
            ("workflow_resume", "Resume a paused workflow with a new serial driver.", self.resume),
            ("workflow_pause", "Pause a workflow at its current boundary.", self.pause),
            ("workflow_cancel", "Cancel a workflow without deleting its history.", self.cancel),
            ("workflow_approve", "Approve the node or checkpoint awaiting review.", self.approve),
        ):
            registrar.add_tool(
                ToolDefinition(
                    name=name,
                    description=description,
                    input_schema={
                        "type": "object",
                        "properties": {"workflow_id": {"type": "string"}},
                        "required": ["workflow_id"],
                    },
                    concurrency_class="workflow_state",
                ),
                handler,
                audiences=main_direct,
            )
        registrar.add_tool(
            ToolDefinition(
                name="workflow_retry_node",
                description="Return a failed, blocked, or interrupted workflow node to pending.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "workflow_id": {"type": "string"},
                        "node_id": {"type": "string"},
                    },
                    "required": ["workflow_id", "node_id"],
                },
                concurrency_class="workflow_state",
            ),
            self.retry_node,
            audiences=main_direct,
        )
        registrar.add_tool(
            ToolDefinition(
                name="workflow_complete_node",
                description=(
                    "Complete the currently running workflow node with structured criterion "
                    "results and evidence. Call this only after finishing the assigned node."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "workflow_id": {"type": "string"},
                        "node_id": {"type": "string"},
                        "attempt_id": {"type": "string"},
                        "outcome": {
                            "type": "string",
                            "enum": ["succeeded", "failed", "blocked"],
                        },
                        "summary": {"type": "string"},
                        "criteria": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "criterion": {"type": "string"},
                                    "passed": {"type": "boolean"},
                                    "evidence": {"type": "array", "items": {"type": "object"}},
                                },
                                "required": ["criterion", "passed"],
                            },
                        },
                        "evidence": {"type": "array", "items": {"type": "object"}},
                    },
                    "required": [
                        "workflow_id",
                        "node_id",
                        "attempt_id",
                        "outcome",
                        "summary",
                        "criteria",
                        "evidence",
                    ],
                },
                concurrency_class="workflow_state",
                direct_callable=False,
            ),
            self.complete_node,
            audiences={ToolAudience.MAIN_AGENT},
        )

    def create(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> ToolResult:
        return self._call(
            "workflow_create",
            lambda: self._created(
                self.store.create(
                    self._session(context), arguments, actor=self._actor(context)
                )
            ),
        )

    def validate(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> ToolResult:
        _ = context
        return self._call(
            "workflow_validate",
            lambda: {"valid": True, "definition": self.store.validate_definition(arguments)},
        )

    def get(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        def operation() -> dict[str, Any]:
            view = str(arguments.get("view") or "summary")
            session_id = self._session(context)
            if view == "list":
                return {"workflows": self.store.list(session_id)}
            workflow_id = str(arguments.get("workflow_id") or "") or None
            workflow = self.store.get(session_id, workflow_id)
            if view == "summary":
                return {"workflow": self.store.summary(workflow)}
            if view == "history":
                return {
                    "workflow_id": workflow["workflow_id"],
                    "revision": workflow["revision"],
                    "audit": workflow["audit"],
                }
            return {"workflow": workflow}

        return self._call("workflow_get", operation)

    def patch(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        return self._call(
            "workflow_patch",
            lambda: {
                "workflow": self.store.summary(
                    self.store.patch(
                        self._session(context),
                        str(arguments.get("workflow_id") or ""),
                        int(arguments.get("base_revision", 0)),
                        arguments.get("operations"),
                        actor=self._actor(context),
                    )
                )
            },
        )

    def start(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        return self._start_or_resume(arguments, context, resume=False)

    def resume(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        return self._start_or_resume(arguments, context, resume=True)

    def pause(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        return self._deferred_control("workflow_pause", arguments, context, self.store.pause)

    def cancel(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        return self._deferred_control("workflow_cancel", arguments, context, self.store.cancel)

    def retry_node(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        workflow_id = str(arguments.get("workflow_id") or "")
        node_id = str(arguments.get("node_id") or "")
        try:
            workflow = self.store.get(self._session(context), workflow_id)
            node_run = workflow["run"]["nodes"].get(node_id)
            if not node_run or node_run["status"] not in {"failed", "blocked", "interrupted"}:
                raise WorkflowConflictError(f"Node '{node_id}' is not retryable.")
        except Exception as exc:  # noqa: BLE001
            return self._error("workflow_retry_node", exc)

        def after_append() -> None:
            self.store.retry_node(
                self._session(context), workflow_id, node_id, actor=self._actor(context)
            )

        return ToolResult(
            tool_name="workflow_retry_node",
            success=True,
            output={"workflow_id": workflow_id, "node_id": node_id, "status": "retry_requested"},
            after_append=after_append,
        )

    def approve(self, arguments: dict[str, object], context: ToolExecutionContext) -> ToolResult:
        workflow_id = str(arguments.get("workflow_id") or "")
        try:
            session_id, agent_runtime_id, conduit = self._coordination(context)
            workflow = self.store.get(session_id, workflow_id)
            if not workflow["run"].get("review_node_id"):
                raise WorkflowConflictError("The workflow has no node awaiting review.")
            driver_runtime_id = str(workflow["run"].get("driver_runtime_id") or "")
            if not driver_runtime_id:
                driver_runtime_id = str(conduit.create_runtime(self.driver_kind) or "")
                if not driver_runtime_id:
                    raise RuntimeError("The workflow driver could not be admitted.")
        except Exception as exc:  # noqa: BLE001
            return self._error("workflow_approve", exc)

        def after_append() -> None:
            approved = self.store.approve(session_id, workflow_id, actor=self._actor(context))
            if approved["run"]["status"] != "running":
                return
            if not approved["run"].get("driver_runtime_id"):
                approved["run"]["driver_runtime_id"] = driver_runtime_id
                approved["run"]["agent_runtime_id"] = agent_runtime_id
                # Persist the driver through the normal resume transition is not legal
                # after approval, so use the store's narrow rebind operation.
                self.store.rebind_driver(
                    session_id,
                    workflow_id,
                    driver_runtime_id=driver_runtime_id,
                    agent_runtime_id=agent_runtime_id,
                )
            admitted = self._send_driver(
                conduit,
                driver_runtime_id,
                WorkflowDriverRuntime.PortDataType.ADVANCE,
                session_id=session_id,
                workflow_id=workflow_id,
                parent_runtime_id=agent_runtime_id,
                actor=self._actor(context),
            )
            if not admitted:
                self.store.driver_failed(
                    session_id, workflow_id, "Workflow driver rejected the approval."
                )

        return ToolResult(
            tool_name="workflow_approve",
            success=True,
            output={"workflow_id": workflow_id, "status": "approval_requested"},
            yield_after_append=True,
            after_append=after_append,
        )

    def complete_node(
        self, arguments: dict[str, object], context: ToolExecutionContext
    ) -> ToolResult:
        try:
            session_id, agent_runtime_id, conduit = self._coordination(context)
            workflow_id = str(arguments.get("workflow_id") or "")
            node_id = str(arguments.get("node_id") or "")
            attempt_id = str(arguments.get("attempt_id") or "")
            outcome = str(arguments.get("outcome") or "")
            summary = str(arguments.get("summary") or "")
            criteria = arguments.get("criteria")
            evidence = arguments.get("evidence")
            workflow = self.store.get(session_id, workflow_id)
            if workflow["run"].get("agent_runtime_id") != agent_runtime_id:
                raise WorkflowConflictError("Only the assigned main agent may complete this node.")
            self.store.validate_completion(
                session_id,
                workflow_id,
                node_id=node_id,
                attempt_id=attempt_id,
                outcome=outcome,
                summary=summary,
                criteria=criteria,
                evidence=evidence,
            )
            driver_runtime_id = str(workflow["run"].get("driver_runtime_id") or "")
        except Exception as exc:  # noqa: BLE001
            return self._error("workflow_complete_node", exc)

        def after_append() -> None:
            updated = self.store.complete_node(
                session_id,
                workflow_id,
                node_id=node_id,
                attempt_id=attempt_id,
                outcome=outcome,
                summary=summary,
                criteria=criteria,
                evidence=evidence,
                actor=self._actor(context),
            )
            if not driver_runtime_id:
                if updated["run"]["status"] == "running":
                    self.store.driver_failed(
                        session_id,
                        workflow_id,
                        "Workflow driver is unavailable after node completion.",
                    )
                return
            admitted = self._send_driver(
                conduit,
                driver_runtime_id,
                WorkflowDriverRuntime.PortDataType.NODE_RESULT,
                session_id=session_id,
                workflow_id=workflow_id,
                parent_runtime_id=agent_runtime_id,
                node_id=node_id,
                attempt_id=attempt_id,
                actor=self._actor(context),
            )
            if not admitted and updated["run"]["status"] == "running":
                self.store.driver_failed(
                    session_id, workflow_id, "Workflow driver rejected the node result."
                )

        return ToolResult(
            tool_name="workflow_complete_node",
            success=True,
            output={
                "workflow_id": workflow_id,
                "node_id": node_id,
                "attempt_id": attempt_id,
                "outcome": outcome,
                "status": "completion_validated",
            },
            agent_payload={
                "success": True,
                "workflow_id": workflow_id,
                "node_id": node_id,
                "outcome": outcome,
                "message": "Node completion will be committed after this tool result.",
            },
            yield_after_append=True,
            after_append=after_append,
        )

    def _start_or_resume(
        self,
        arguments: dict[str, object],
        context: ToolExecutionContext,
        *,
        resume: bool,
    ) -> ToolResult:
        tool_name = "workflow_resume" if resume else "workflow_start"
        try:
            session_id, agent_runtime_id, conduit = self._coordination(context)
            workflow_id = str(arguments.get("workflow_id") or "")
            self.store.validate_driver_start(session_id, workflow_id, resume=resume)
            driver_runtime_id = str(conduit.create_runtime(self.driver_kind) or "")
            if not driver_runtime_id:
                raise RuntimeError("The workflow driver could not be admitted.")
        except Exception as exc:  # noqa: BLE001
            return self._error(tool_name, exc)

        def after_append() -> None:
            admitted = self._send_driver(
                conduit,
                driver_runtime_id,
                WorkflowDriverRuntime.PortDataType.START,
                session_id=session_id,
                workflow_id=workflow_id,
                parent_runtime_id=agent_runtime_id,
                agent_runtime_id=agent_runtime_id,
                resume=resume,
                actor=self._actor(context),
            )
            if not admitted:
                self.store.driver_failed(
                    session_id, workflow_id, "Workflow driver rejected its start package."
                )

        return ToolResult(
            tool_name=tool_name,
            success=True,
            output={
                "workflow_id": workflow_id,
                "driver_runtime_id": driver_runtime_id,
                "status": "resume_requested" if resume else "start_requested",
            },
            yield_after_append=True,
            after_append=after_append,
        )

    def _deferred_control(
        self,
        tool_name: str,
        arguments: dict[str, object],
        context: ToolExecutionContext,
        operation: Callable[..., dict[str, Any]],
    ) -> ToolResult:
        workflow_id = str(arguments.get("workflow_id") or "")
        try:
            session_id = self._session(context)
            workflow = self.store.get(session_id, workflow_id)
            if tool_name == "workflow_pause" and workflow["run"]["status"] in {
                "completed",
                "cancelled",
                "draft",
            }:
                raise WorkflowConflictError(
                    f"Cannot pause workflow from status '{workflow['run']['status']}'."
                )
            if tool_name == "workflow_cancel" and workflow["run"]["status"] == "completed":
                raise WorkflowConflictError("A completed workflow cannot be cancelled.")
            driver_runtime_id = str(workflow["run"].get("driver_runtime_id") or "")
        except Exception as exc:  # noqa: BLE001
            return self._error(tool_name, exc)

        def after_append() -> None:
            operation(session_id, workflow_id, actor=self._actor(context))
            if driver_runtime_id and context.conduit is not None:
                self._send_driver(
                    context.conduit,
                    driver_runtime_id,
                    WorkflowDriverRuntime.PortDataType.ADVANCE,
                    session_id=session_id,
                    workflow_id=workflow_id,
                    parent_runtime_id=context.source_runtime_id,
                    actor=self._actor(context),
                )

        return ToolResult(
            tool_name=tool_name,
            success=True,
            output={
                "workflow_id": workflow_id,
                "status": f"{tool_name.removeprefix('workflow_')}_requested",
            },
            yield_after_append=True,
            after_append=after_append,
        )

    @staticmethod
    def _send_driver(conduit: Any, runtime_id: str, data_type: Any, **data: Any) -> bool:
        return conduit.get_port(runtime_id).send(build_package(data_type, **data)) == PORT_ACCEPTED

    def _coordination(self, context: ToolExecutionContext) -> tuple[str, str, Any]:
        session_id = self._session(context)
        agent_runtime_id = str(context.source_runtime_id or "").strip()
        if not agent_runtime_id:
            raise RuntimeError("Workflow coordination requires a source runtime.")
        if context.conduit is None:
            raise RuntimeError("Workflow coordination requires a runtime conduit.")
        return session_id, agent_runtime_id, context.conduit

    @staticmethod
    def _session(context: ToolExecutionContext) -> str:
        session_id = str(context.session_id or "").strip()
        if not session_id:
            raise RuntimeError("Workflow tools require a session.")
        return session_id

    @staticmethod
    def _actor(context: ToolExecutionContext) -> str:
        return "user" if context.command_call_id else "agent"

    def _created(self, workflow: dict[str, Any]) -> dict[str, Any]:
        return {"workflow": self.store.summary(workflow)}

    def _call(self, tool_name: str, operation: Callable[[], dict[str, Any]]) -> ToolResult:
        try:
            output = operation()
        except Exception as exc:  # noqa: BLE001
            return self._error(tool_name, exc)
        return ToolResult(tool_name=tool_name, success=True, output=output)

    @staticmethod
    def _error(tool_name: str, error: BaseException) -> ToolResult:
        known = isinstance(
            error,
            (WorkflowValidationError, WorkflowConflictError, WorkflowNotFoundError, ValueError),
        )
        return ToolResult(
            tool_name=tool_name,
            success=False,
            error=str(error) if known else f"Workflow operation failed: {error}",
        )
