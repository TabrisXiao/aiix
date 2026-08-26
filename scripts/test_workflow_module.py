"""Exercise the official workflow module's graph, store, context, and driver."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import os
import tempfile
import threading
import time

from aiix.bootstrap import build_application, build_orchestrator
from aiix.domain.inference import InferenceOrigin, InferenceTarget
from aiix.modules import ModuleContextRequest
from aiix.modules.installer import ModuleInstaller
from aiix.orchestration.ports import (
    PORT_ACCEPTED,
    InterfaceEndpoint,
    PortPackage,
    build_package,
    read_package,
)
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall
from aiix.runtime.runtime_modules import AgentRuntimeModule
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.runtime.tool_registry import ToolExecutionContext
from aiix_interface import EventBus, GatewayClient, InterfaceConfig
from modules.workflow.context import contribute_workflow_context
from modules.workflow.graph import WorkflowValidationError
from modules.workflow.runtime import WorkflowDriverRuntime
from modules.workflow.store import WorkflowConflictError, WorkflowStore


def _definition(*, review: bool = False) -> dict[str, object]:
    return {
        "title": "Authentication project",
        "goal": "Deliver tested token validation.",
        "terminal_node_id": "verify",
        "advance_mode": "review_each_node" if review else "automatic",
        "failure_policy": "pause",
        "nodes": [
            {
                "node_id": "implement",
                "title": "Implement validation",
                "objective": "Validate token signatures.",
                "acceptance_criteria": ["Invalid signatures are rejected"],
                "depends_on": [],
                "kind": "task",
                "rank": 10,
            },
            {
                "node_id": "verify",
                "title": "Verify validation",
                "objective": "Run focused validation tests.",
                "acceptance_criteria": ["Focused tests pass"],
                "depends_on": ["implement"],
                "kind": "verification",
                "rank": 20,
            },
        ],
    }


def _criteria(text: str) -> list[dict[str, object]]:
    return [
        {
            "criterion": text,
            "passed": True,
            "evidence": [{"type": "test", "reference": "focused-test"}],
        }
    ]


class _Port:
    def __init__(self) -> None:
        self.packages = []

    def send(self, package) -> str:
        self.packages.append(package)
        return PORT_ACCEPTED


class _Conduit:
    def __init__(self) -> None:
        self.ports: dict[str, _Port] = {}

    def get_port(self, target_id: str) -> _Port:
        return self.ports.setdefault(target_id, _Port())


class _WorkflowCreateGateway:
    """Request one nested workflow tool call, then verify its persisted context."""

    def __init__(self) -> None:
        self.calls = 0

    def complete_context(self, context):
        self.calls += 1
        if self.calls == 1:
            assert "workflow_create" in {tool.name for tool in context.tools}
            return ModelResponse(
                content="Creating the requested workflow.",
                tool_calls=[
                    RequestedToolCall(
                        id="provider_workflow_create",
                        name="workflow_create",
                        arguments=_definition(review=True),
                    )
                ],
            )

        tool_turn = next(message for message in context.messages if message.tool_calls)
        persisted_arguments = tool_turn.tool_calls[0].to_dict()["arguments"]
        assert isinstance(persisted_arguments["nodes"], list)
        assert isinstance(persisted_arguments["nodes"][0], dict)
        assert persisted_arguments["nodes"][0]["node_id"] == "implement"
        tool_result = next(
            message
            for message in context.messages
            if message.origin == "tool" and message.kind == "tool_result"
        )
        assert '"success": true' in tool_result.content
        return ModelResponse(content="The workflow graph was created in draft state.")


def _runtime_context(conduit: _Conduit):
    return SimpleNamespace(
        runtime_id="runtime_workflow_driver",
        conduit=conduit,
        cancellation=SimpleNamespace(cancel=lambda: None),
    )


def _test_graph_and_store(root: Path) -> None:
    store = WorkflowStore(root / "store", {})
    store.start()
    workflow = store.create("session_one", _definition(), actor="user")
    workflow_id = workflow["workflow_id"]
    assert workflow["revision"] == 1
    assert store.summary(workflow)["ready_node_ids"] == ["implement"]

    patched = store.patch(
        "session_one",
        workflow_id,
        1,
        [
            {
                "op": "add_node",
                "node": {
                    "node_id": "fix_issue",
                    "title": "Fix issue",
                    "objective": "Correct a discovered issue.",
                    "acceptance_criteria": ["Issue regression passes"],
                    "depends_on": ["implement"],
                    "kind": "task",
                    "rank": 15,
                },
            },
            {
                "op": "set_dependencies",
                "node_id": "verify",
                "depends_on": ["fix_issue"],
            },
        ],
        actor="user",
    )
    assert patched["revision"] == 2
    assert patched["definition"]["nodes"]["verify"]["depends_on"] == ["fix_issue"]
    try:
        store.patch("session_one", workflow_id, 1, [], actor="user")
    except WorkflowConflictError:
        pass
    else:
        raise AssertionError("A stale workflow revision was accepted.")

    invalid = _definition()
    invalid["nodes"] = list(invalid["nodes"]) + [
        {
            "node_id": "orphan",
            "title": "Orphan",
            "objective": "Do disconnected work.",
            "acceptance_criteria": ["Done"],
            "depends_on": [],
            "kind": "task",
            "rank": 99,
        }
    ]
    try:
        store.validate_definition(invalid)
    except WorkflowValidationError:
        pass
    else:
        raise AssertionError("A disconnected node was accepted.")

    second = store.create("session_one", _definition(), actor="user")
    try:
        store.validate_driver_start(
            "session_one", second["workflow_id"], resume=False
        )
    except WorkflowConflictError:
        pass
    else:
        raise AssertionError("A second active workflow was accepted for one session.")


def _test_serial_driver_and_context(root: Path) -> None:
    store = WorkflowStore(root / "driver", {})
    store.start()
    snapshots = []
    remove_listener = store.subscribe_task_flow(snapshots.append)
    workflow = store.create("session_driver", _definition(), actor="agent")
    workflow_id = workflow["workflow_id"]
    conduit = _Conduit()
    runtime = WorkflowDriverRuntime(store)
    context = _runtime_context(conduit)
    started = runtime.run(
        context,
        build_package(
            WorkflowDriverRuntime.PortDataType.START,
            session_id="session_driver",
            workflow_id=workflow_id,
            parent_runtime_id="runtime_agent",
            agent_runtime_id="runtime_agent",
            actor="agent",
        ),
    )
    assert started["action"] == "dispatched"
    assert started["node_id"] == "implement"
    assert [node.status for node in snapshots[-1].nodes] == ["running", "pending"]
    agent_port = conduit.get_port("runtime_agent")
    assert len(agent_port.packages) == 1
    data_type, package_data = read_package(agent_port.packages[0])
    assert data_type is AgentRuntimeModule.PortDataType.SESSION_INPUT
    assert "workflow_complete_node" in package_data["content"]

    active = store.get("session_driver", workflow_id)
    attempt_id = active["run"]["nodes"]["implement"]["attempt_id"]
    request = ModuleContextRequest(
        origin=InferenceOrigin(
            session_id="session_driver",
            runtime_id="runtime_agent",
            agent_type="task_execution_assistant",
            workspace=".",
        ),
        target=InferenceTarget(model="mock", adapter_type="mock", credential_name="mock"),
        messages=(),
        session_config={},
    )
    blocks = contribute_workflow_context(store, request)
    assert len(blocks) == 1
    assert "CURRENT NODE: implement" in blocks[0].content

    store.complete_node(
        "session_driver",
        workflow_id,
        node_id="implement",
        attempt_id=attempt_id,
        outcome="succeeded",
        summary="Validation implemented.",
        criteria=_criteria("Invalid signatures are rejected"),
        evidence=[{"type": "test", "reference": "test_validation"}],
        actor="agent",
    )
    advanced = runtime.run(
        context,
        build_package(
            WorkflowDriverRuntime.PortDataType.NODE_RESULT,
            session_id="session_driver",
            workflow_id=workflow_id,
        ),
    )
    assert advanced["action"] == "dispatched"
    assert advanced["node_id"] == "verify"
    assert len(agent_port.packages) == 2
    assert [node.status for node in snapshots[-1].nodes] == ["succeeded", "running"]

    active = store.get("session_driver", workflow_id)
    verify_attempt = active["run"]["nodes"]["verify"]["attempt_id"]
    store.complete_node(
        "session_driver",
        workflow_id,
        node_id="verify",
        attempt_id=verify_attempt,
        outcome="succeeded",
        summary="Focused tests passed.",
        criteria=_criteria("Focused tests pass"),
        evidence=[{"type": "test", "reference": "test_validation"}],
        actor="agent",
    )
    completed = store.get("session_driver", workflow_id)
    assert completed["run"]["status"] == "completed"
    assert [node.status for node in snapshots[-1].nodes] == ["succeeded", "succeeded"]
    remove_listener()


def _test_review_and_recovery(root: Path) -> None:
    data_dir = root / "recovery"
    store = WorkflowStore(data_dir, {})
    store.start()
    workflow = store.create("session_review", _definition(review=True), actor="user")
    workflow_id = workflow["workflow_id"]
    store.start_driver(
        "session_review",
        workflow_id,
        driver_runtime_id="runtime_driver",
        agent_runtime_id="runtime_agent",
        resume=False,
        actor="user",
    )
    claimed = store.claim_next_node("session_review", workflow_id)
    attempt_id = claimed["node_run"]["attempt_id"]
    store.complete_node(
        "session_review",
        workflow_id,
        node_id="implement",
        attempt_id=attempt_id,
        outcome="succeeded",
        summary="Implemented.",
        criteria=_criteria("Invalid signatures are rejected"),
        evidence=[],
        actor="agent",
    )
    waiting = store.get("session_review", workflow_id)
    assert waiting["run"]["status"] == "awaiting_review"
    assert waiting["run"]["review_node_id"] == "implement"
    approved = store.approve("session_review", workflow_id, actor="user")
    assert approved["run"]["status"] == "running"

    # Leave the next node running and construct a fresh store as a process restart.
    store.claim_next_node("session_review", workflow_id)
    store.stop()
    recovered_store = WorkflowStore(data_dir, {})
    recovered_store.start()
    recovered = recovered_store.get("session_review", workflow_id)
    assert recovered["run"]["status"] == "paused"
    assert recovered["run"]["driver_runtime_id"] is None
    assert recovered["run"]["nodes"]["verify"]["status"] == "interrupted"


def _test_official_composition(root: Path) -> None:
    published: list[PortPackage] = []
    app = build_application(
        data_root=root / "application",
        tool_gateway=DisabledToolGateway(),
        modules_config={"workflow": {"enabled": True, "settings": {}}},
        event_publisher=published.append,
    )
    try:
        assert app.module_manager.enabled_ids == ("workflow",)
        assert app.module_manager.runtime_kinds == ("module.workflow.driver",)
        definitions = {
            definition.name: definition
            for definition in app.exec_tool_registry.list_definitions()
            if definition.name.startswith("workflow_")
        }
        assert set(definitions) == {
            "workflow_approve",
            "workflow_cancel",
            "workflow_complete_node",
            "workflow_create",
            "workflow_get",
            "workflow_patch",
            "workflow_pause",
            "workflow_resume",
            "workflow_retry_node",
            "workflow_start",
            "workflow_validate",
        }
        assert definitions["workflow_get"].direct_callable is True
        assert definitions["workflow_complete_node"].direct_callable is False
        created = app.exec_tool_registry.call(
            "workflow_create",
            _definition(),
            ToolExecutionContext(
                signature="sig_workflow_create",
                session_id="session_composed",
                command_call_id="command_workflow_create",
            ),
        )
        assert created.success is True
        assert created.output["workflow"]["status"] == "draft"
        flow_update = published[-1]
        assert flow_update.data_type is InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED
        assert flow_update.session_id == "session_composed"
        assert flow_update.payload.name == "Authentication project"
        assert [node.name for node in flow_update.payload.nodes] == [
            "Implement validation",
            "Verify validation",
        ]
        assert [node.status for node in flow_update.payload.nodes] == [
            "pending",
            "pending",
        ]
    finally:
        app.stop()


def _test_bundled_default_config() -> None:
    from aiix.orchestration.workspace import default_core_config

    workflow_config = default_core_config()["modules"]["workflow"]
    assert workflow_config == {
        "enabled": False,
        "settings": {
            "default_advance_mode": "automatic",
            "max_nodes": 100,
            "max_audit_events": 500,
        },
    }


def _test_orchestrator_tool_and_port_path(root: Path) -> None:
    """Exercise direct tool inversion, module admission, and agent inbox routing."""

    old_backend = os.environ.get("AIIX_MODEL_BACKEND")
    os.environ["AIIX_MODEL_BACKEND"] = "mock"
    bus = EventBus()
    thread = None
    try:
        workspace = root / "orchestrator"
        ModuleInstaller(workspace).enable("workflow")
        config = InterfaceConfig.load(workspace=workspace)
        orchestrator, _ = build_orchestrator(bus=bus)
        thread = threading.Thread(target=orchestrator.run_forever, daemon=True)
        thread.start()
        client = GatewayClient(config, bus, core_tool_service=orchestrator)
        client.attach()
        client.init_workspace()
        client.check_status()
        client.create_session()

        created = client.call_tool("workflow_create", _definition())
        workflow_id = str(created["result"]["output"]["workflow"]["workflow_id"])
        started = client.call_tool("workflow_start", {"workflow_id": workflow_id})
        assert started["result"]["success"] is True

        context = orchestrator.context
        assert context is not None
        loaded = context.module_manager._loaded["workflow"]  # noqa: SLF001
        store = loaded.instance.store
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            workflow = store.get(client.session_id, workflow_id)
            if workflow["run"]["current_node_id"] == "implement":
                break
            time.sleep(0.02)
        else:
            raise AssertionError("The workflow driver did not dispatch its first node.")
        assert workflow["run"]["status"] == "running"
        assert any(
            runtime.record.runtime_kind == "module.workflow.driver"
            for runtime in context.runtime_registry.list_session(client.session_id)
        )
    finally:
        bus.close_input()
        if thread is not None:
            thread.join(timeout=5)
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend


def _test_agent_nested_workflow_persistence(root: Path) -> None:
    """Persist nested workflow arguments through a complete model-driven tool turn."""

    workspace = root / "agent_nested_workflow"
    ModuleInstaller(workspace).enable("workflow")
    gateway = _WorkflowCreateGateway()
    bus = EventBus()
    orchestrator, _ = build_orchestrator(model_gateway=gateway, bus=bus)
    thread = threading.Thread(target=orchestrator.run_forever, daemon=True)
    thread.start()
    try:
        config = InterfaceConfig.load(workspace=workspace)
        client = GatewayClient(config, bus, core_tool_service=orchestrator)
        client.attach()
        client.init_workspace()
        client.check_status()
        client.create_session()
        signature = client.send_message("Create the workflow graph.")

        deadline = time.monotonic() + 10
        final = None
        while time.monotonic() < deadline:
            package = client.inbox.poll(timeout=0.1)
            if not isinstance(package, PortPackage) or package.signature != signature:
                continue
            if package.data_type is InterfaceEndpoint.PortDataType.ERROR:
                raise AssertionError(str(package.payload))
            if package.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE:
                final = package
                break
        assert final is not None, "The nested workflow tool turn did not finish."
        assert final.payload.content == "The workflow graph was created in draft state."
        assert gateway.calls == 2

        context = orchestrator.context
        assert context is not None
        session = context.session_service.get_session(client.session_id)
        tool_message = next(
            message
            for message in session.agents[session.main_runtime_id].messages
            if message.tool_calls
        )
        arguments = tool_message.tool_calls[0]["arguments"]
        assert isinstance(arguments["nodes"], list)
        assert isinstance(arguments["nodes"][0], dict)
        assert arguments["nodes"][0]["node_id"] == "implement"
    finally:
        bus.close_input()
        thread.join(timeout=5)
        orchestrator.stop()


def main() -> int:
    _test_bundled_default_config()
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_graph_and_store(root)
        _test_serial_driver_and_context(root)
        _test_review_and_recovery(root)
        _test_official_composition(root)
        _test_orchestrator_tool_and_port_path(root)
        _test_agent_nested_workflow_persistence(root)
    print("official workflow module graph, store, context, driver, and tools: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
