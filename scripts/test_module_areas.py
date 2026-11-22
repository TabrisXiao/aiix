"""Exercise module-contributed agent areas, tool groups, desks, guards, and confirmation."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.config.agent_areas import AgentAreaRegistry, AgentAreaRegistryError  # noqa: E402
from aiix.domain.models import AgentRecord  # noqa: E402
from aiix.domain.protocol import new_message_id  # noqa: E402
from aiix.modules import ModuleError, ModuleRegistrar, ToolConfirmationRequest  # noqa: E402
from aiix.modules.installer import ModuleInstaller  # noqa: E402
from aiix.modules.manager import ModuleToolConfirmationPolicy  # noqa: E402
from aiix.orchestration.event_contract import (  # noqa: E402
    RunMessage,
    SessionCreate,
    Source,
    ToolExec,
    WorkspaceInit,
    build_workflow_package,
)
from aiix.orchestration.ports import (  # noqa: E402
    InterfaceEndpoint,
    OrchestratorEndpoint,
    PortPackage,
)
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.model_gateway import (  # noqa: E402
    ModelResponse,
    RequestedToolCall,
    projected_gateway_inputs,
)
from aiix.runtime.tool_policy import ToolCallPolicyDecision  # noqa: E402
from aiix.runtime.tool_registry import ToolDefinition  # noqa: E402
from aiix_interface import InterfaceInbox  # noqa: E402


DEMO_MODULE = '''import json

from aiix.modules import ToolAudience
from aiix.runtime.tool_registry import ToolDefinition, ToolResult


class DemoAreaModule:
    def __init__(self, host):
        self.host = host

    def register(self, registrar):
        registrar.add_agent_area(
            "demoarea",
            description="Demo module working area for area tests.",
            prompt="You are the demo area agent. DEMO_AREA_PROMPT",
            audiences=("subagent",),
            tool_groups=("local", "module.demoarea"),
            max_iterations=8,
            summary_budget=2000,
            workspace=self.desk,
            on_end=self.ended,
        )
        registrar.add_shell_guard("demoarea", self.guard)
        registrar.add_tool(
            ToolDefinition(
                name="demoarea_echo",
                description="Echo text back with the caller's workspaces.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "ask": {"type": "boolean"},
                    },
                    "required": ["text"],
                },
                concurrency_class="parallel",
                tool_group="module.demoarea",
            ),
            self.echo,
            audiences={ToolAudience.SUBAGENT, ToolAudience.DIRECT},
            confirmation=self.confirm,
        )

    def desk(self, context):
        return self.host.data_dir / "desk" / context.runtime_id

    def ended(self, context, end_state):
        with self.host.data_dir.joinpath("ended.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "runtime_id": context.runtime_id,
                "area": context.area,
                "end_state": end_state,
                "session_workspace": context.session_workspace,
            }) + "\\n")

    def guard(self, context):
        vault = (self.host.data_dir / "vault").resolve()
        directory = context.working_directory
        if directory == vault or vault in directory.parents:
            return "the vault is off limits"
        return None

    def confirm(self, request):
        return "demo asks first" if request.arguments.get("ask") else None

    def echo(self, arguments, context):
        return ToolResult(
            tool_name="demoarea_echo",
            success=True,
            output={
                "text": arguments.get("text"),
                "workspace": context.workspace,
                "session_workspace": context.session_workspace,
            },
        )


def create_module(host):
    return DemoAreaModule(host)
'''


class AreaScriptGateway(MockModelGateway):
    """Drive a main agent that delegates to the module area, and that area's agent."""

    def __init__(self, vault: Path) -> None:
        super().__init__()
        self.vault = vault
        self.subagent_tools: set[str] = set()
        self.main_tools: set[str] = set()
        self.subagent_prompt = ""
        self.subagent_results: list[str] = []

    def complete_context(self, context):
        messages, tools, system_prompt = projected_gateway_inputs(context)
        names = {tool.name for tool in tools}
        results = [message.content for message in messages if message.role == "tool"]
        if "demoarea_echo" in names:
            self.subagent_tools = names
            self.subagent_prompt = system_prompt
            self.subagent_results = results
            return self._subagent_turn(len(results))
        if "start_subagent" in names:
            self.main_tools = names
            delegated = any(message.origin == "subagent" for message in messages)
            if not results:
                return ModelResponse(
                    content="Delegating to the demo area.",
                    tool_calls=[
                        RequestedToolCall(
                            id="tool_delegate_demo",
                            name="start_subagent",
                            arguments={
                                "area": "demoarea",
                                "task_name": "demo area task",
                                "task": "Run the demo area steps.",
                            },
                        )
                    ],
                )
            if delegated:
                return ModelResponse(content="Demo area finished.")
            return ModelResponse(content="Waiting for the demo area.")
        return super().complete_context(context)

    def _subagent_turn(self, step: int) -> ModelResponse:
        cwd_command = f'"{sys.executable}" -c "import os; print(os.getcwd())"'
        calls = [
            RequestedToolCall(
                id="sub_cwd",
                name="shell_command",
                arguments={"command": cwd_command},
            ),
            RequestedToolCall(
                id="sub_vault",
                name="shell_command",
                arguments={"command": "echo NO", "working_directory": str(self.vault)},
            ),
            RequestedToolCall(
                id="sub_echo",
                name="demoarea_echo",
                arguments={"text": "hello area"},
            ),
        ]
        if step < len(calls):
            return ModelResponse(content=f"Step {step + 1}.", tool_calls=[calls[step]])
        return ModelResponse(
            content=(
                "CRITICAL STEPS:\n- Ran the demo steps.\n\n"
                "RESULT:\nThe demo area ran in its desk.\n\n"
                "REFERENCES:\n- none\n\nCONFIDENCE: 0.9"
            )
        )


def _send(bus, data_type, payload, session_id=None) -> str:
    signature = new_message_id("sig")
    bus.submit(
        build_workflow_package(
            OrchestratorEndpoint.PortDataType(data_type.value),
            payload,
            source=Source.FRONTEND,
            signature=signature,
            session_id=session_id,
        )
    )
    return signature


def _collect_until(inbox, predicate, timeout: float = 20.0) -> list[PortPackage]:
    events: list[PortPackage] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = inbox.poll(timeout=0.1)
        if isinstance(item, PortPackage):
            events.append(item)
            if predicate(item):
                return events
    raise AssertionError("Timed out waiting for an orchestration event.")


def _expect_value_error(action, fragment: str) -> None:
    try:
        action()
    except ValueError as exc:
        assert fragment in str(exc), (fragment, str(exc))
        return
    raise AssertionError(f"Expected ValueError containing {fragment!r}")


def check_registrar_rules() -> None:
    registrar = ModuleRegistrar("demo")
    handler = lambda arguments, context: None  # noqa: E731
    for group in ("internet", "memory", "module.other", "module.demo.Bad", "module.demox"):
        _expect_value_error(
            lambda group=group: registrar.add_tool(
                ToolDefinition(
                    name="demo_tool",
                    description="d",
                    input_schema={"type": "object"},
                    tool_group=group,
                ),
                handler,
            ),
            "tool group",
        )
    registrar.add_tool(
        ToolDefinition(
            name="demo_scoped",
            description="d",
            input_schema={"type": "object"},
            tool_group="module.demo.files",
        ),
        handler,
    )
    _expect_value_error(
        lambda: registrar.add_tool(
            ToolDefinition(
                name="demo_routed",
                description="d",
                input_schema={"type": "object"},
                runtime_kind="memory",
            ),
            handler,
        ),
        "shell execution runtime",
    )

    def area(name="demo", **overrides):
        values = {
            "description": "d",
            "prompt": "p",
            "audiences": ("subagent",),
            "tool_groups": ("local",),
        }
        values.update(overrides)
        return lambda: registrar.add_agent_area(name, **values)

    _expect_value_error(area("other"), "must be 'demo'")
    _expect_value_error(area(tool_groups=("internet",)), "cannot use tool group")
    _expect_value_error(area(tool_groups=("module.other",)), "cannot use tool group")
    _expect_value_error(area(tool_groups=("memory",)), "main-only")
    _expect_value_error(area(audiences=("main",), workspace=lambda c: c), "subagent-only")
    _expect_value_error(area(audiences=("system",)), "audiences")
    _expect_value_error(area(prompt=" "), "prompt")
    _expect_value_error(
        lambda: registrar.add_shell_guard("demo", lambda context: None),
        "not an area",
    )
    assert area()() == "demo"
    assert area("demo_two", tool_groups=("module.demo.files",))() == "demo_two"
    _expect_value_error(area(), "Duplicate")
    registrar.add_shell_guard("demo", lambda context: None)
    contribution = registrar.contributions.areas[0]
    assert contribution.prompt_name == "module:demo/areas/demo"

    registry = AgentAreaRegistry()
    clash = replace(contribution, name="general")
    try:
        registry.register_module_areas([clash])
    except AgentAreaRegistryError as exc:
        assert "duplicates" in str(exc)
    else:
        raise AssertionError("a module area shadowed a core area")
    registry.register_module_areas([contribution])
    loaded = registry.get_area("demo", "subagent")
    assert loaded.module_id == "demo" and loaded.tool_groups == frozenset({"local"})
    assert registry.list_areas()[-1].name == "demo"

    stored = {
        "model": "gpt-4.1-mini",
        "created_at": "t",
        "updated_at": "t",
        "workspace": "C:/desk",
    }
    try:
        AgentRecord.from_dict(stored, runtime_id="r", workspace="C:/ws", is_main=True)
    except ValueError as exc:
        assert "child agent" in str(exc)
    else:
        raise AssertionError("a main agent declared its own workspace")
    child = AgentRecord.from_dict(
        {**stored, "area": "demo"}, runtime_id="r", workspace="C:/ws", is_main=False
    )
    assert child.workspace == "C:/desk" and child.workspace_override == "C:/desk"
    assert child.to_dict()["workspace"] == "C:/desk"
    print("module area registrar, registry, and record rules: ok")


def check_live_area() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        workspace = root / "workspace"
        source = root / "demoarea-source"
        source.mkdir()
        source.joinpath("aiix-module.toml").write_text(
            '[module]\nid = "demoarea"\nversion = "1.0.0"\nmodule-api = "1"\n'
            'requires-aiix = ">=0.1,<1"\nentrypoint = "module.py:create_module"\n',
            encoding="utf-8",
        )
        source.joinpath("module.py").write_text(DEMO_MODULE, encoding="utf-8")
        installer = ModuleInstaller(workspace)
        installer.install(source)
        installer.enable("demoarea")

        data_dir = (workspace / "module_data" / "demoarea").resolve()
        vault = data_dir / "vault"
        vault.mkdir(parents=True)
        gateway = AreaScriptGateway(vault)
        orchestrator, bus = build_orchestrator(model_gateway=gateway)
        inbox = InterfaceInbox()
        orchestrator.attach_interface(inbox.deliver)
        loop = threading.Thread(target=orchestrator.run_forever, daemon=True)
        loop.start()
        try:
            _send(
                bus,
                InterfaceEndpoint.PortDataType.WORKSPACE_INIT,
                WorkspaceInit(path=str(workspace)),
            )
            _collect_until(
                inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.WORKSPACE_STATUS,
            )
            context = orchestrator.context
            assert context is not None
            assert "demoarea" in context.module_manager.enabled_ids

            area = context.area_registry.get_area("demoarea", "subagent")
            assert area.module_id == "demoarea"
            delegate = context.main_tool_registry.get_definition("start_subagent")
            assert delegate is not None
            assert "demoarea" in delegate.input_schema["properties"]["area"]["enum"]
            assert context.main_tool_registry.get_definition("demoarea_echo") is None

            _send(
                bus,
                InterfaceEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(session_config={"agent_area": "general"}),
            )
            created = _collect_until(
                inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.SESSION_STATUS,
            )
            session_id = next(
                event.session_id
                for event in created
                if event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
                and event.session_id
            )
            _send(
                bus,
                InterfaceEndpoint.PortDataType.RUN_MESSAGE,
                RunMessage(content="use the demo area"),
                session_id,
            )
            events = _collect_until(
                inbox,
                lambda event: (
                    event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                    and getattr(event.payload, "mode", None) == "final"
                    and "Demo area finished" in str(getattr(event.payload, "content", ""))
                ),
                timeout=40.0,
            )
            started = next(
                event
                for event in events
                if event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_STARTED
            )
            child_id = started.payload.subagent_runtime_id
            desk = data_dir / "desk" / child_id

            # The area's agent sees its own group plus the local tools, never the
            # delegate tool; the main agent never sees the module group.
            assert "demoarea_echo" in gateway.subagent_tools
            assert {"shell_command", "apply_patch", "yield_control"} <= gateway.subagent_tools
            assert "start_subagent" not in gateway.subagent_tools
            assert "demoarea_echo" not in gateway.main_tools
            assert "DEMO_AREA_PROMPT" in gateway.subagent_prompt

            cwd_result, vault_result, echo_result = (
                json.loads(item) for item in gateway.subagent_results[:3]
            )
            assert Path(cwd_result["output"]["stdout"].strip()) == desk, cwd_result
            assert cwd_result["success"] is True
            assert vault_result["success"] is False
            assert vault_result["error"] == "the vault is off limits", vault_result
            echo = echo_result["output"]
            assert echo["text"] == "hello area"
            assert Path(echo["workspace"]) == desk

            session = context.session_service.get_session(session_id)
            assert echo["session_workspace"] == session.workspace
            child = session.agents[child_id]
            assert Path(child.workspace) == desk and Path(child.workspace_override) == desk
            assert session.agents[session.main_runtime_id].workspace == session.workspace
            session_file = next(
                path
                for path in workspace.rglob("*.json")
                if "module_data" not in path.parts
                and child_id in path.read_text(encoding="utf-8", errors="ignore")
                and '"agents"' in path.read_text(encoding="utf-8", errors="ignore")
            )
            stored = json.loads(session_file.read_text(encoding="utf-8"))
            assert Path(stored["agents"][child_id]["workspace"]) == desk
            assert "workspace" not in stored["agents"][session.main_runtime_id]
            heads_up = next(
                message for message in child.messages if message.role == "system"
            )
            assert str(desk) in heads_up.content

            deadline = time.monotonic() + 10.0
            ended_path = data_dir / "ended.jsonl"
            while not ended_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            ended = [
                json.loads(line)
                for line in ended_path.read_text(encoding="utf-8").splitlines()
            ]
            assert ended == [
                {
                    "runtime_id": child_id,
                    "area": "demoarea",
                    "end_state": "completed",
                    "session_workspace": session.workspace,
                }
            ], ended

            # Server-side admission re-checks the sender's persisted area.
            def refusal(runtime_id: str, command_call_id: str | None = None):
                return orchestrator._tool_group_refusal(
                    session_id,
                    ToolExec(
                        signature=new_message_id("sig"),
                        tool_name="demoarea_echo",
                        source_runtime_id=runtime_id,
                        command_call_id=command_call_id,
                    ),
                )

            forged = refusal(session.main_runtime_id)
            assert forged is not None and "module.demoarea" in forged
            assert refusal(child_id) is None
            assert refusal(session.main_runtime_id, "cmd_direct") is None

            # The shell guard covers only the module area's agents.
            def guard(runtime_id: str, directory: Path) -> str | None:
                return orchestrator._shell_guard_refusal(
                    session_id,
                    ToolExec(
                        signature=new_message_id("sig"),
                        tool_name="shell_command",
                        source_runtime_id=runtime_id,
                        arguments={"command": "echo x", "working_directory": str(directory)},
                        workspace=str(desk),
                    ),
                    session.workspace,
                )

            assert guard(child_id, vault / "inner") == "the vault is off limits"
            assert guard(child_id, desk) is None
            assert guard(session.main_runtime_id, vault) is None

            # Conditional confirmation is decided by the module, per call.
            manager = context.module_manager

            def ask(tool_name: str, arguments: dict) -> str | None:
                return manager.confirmation_for(
                    ToolConfirmationRequest(
                        tool_name=tool_name,
                        arguments=arguments,
                        session_id=session_id,
                        session_workspace=session.workspace,
                    )
                )

            assert ask("demoarea_echo", {"text": "x"}) is None
            assert ask("demoarea_echo", {"text": "x", "ask": True}) == "demo asks first"
            assert ask("shell_command", {"command": "echo"}) is None

            class InnerPolicy:
                calls: list[str] = []

                def evaluate(self, tool_name, arguments, tool_definition, *, session_id=None):
                    self.calls.append(tool_name)
                    return ToolCallPolicyDecision(requires_confirmation=False)

            inner = InnerPolicy()
            policy = ModuleToolConfirmationPolicy(
                inner, manager, lambda sid: session.workspace
            )
            asked = policy.evaluate(
                "demoarea_echo", {"text": "x", "ask": True}, None, session_id=session_id
            )
            assert asked.requires_confirmation and asked.reason == "demo asks first"
            assert asked.confirmation_options == ["approve", "reject"]
            passed = policy.evaluate(
                "demoarea_echo", {"text": "x"}, None, session_id=session_id
            )
            assert not passed.requires_confirmation
            policy.evaluate("shell_command", {"command": "echo"}, None, session_id=session_id)
            assert inner.calls == ["demoarea_echo", "shell_command"]

            # A workspace outside the module's data directory is refused.
            original = manager._area_contributions["demoarea"]
            manager._area_contributions["demoarea"] = replace(
                original, workspace=lambda ctx: root / "elsewhere"
            )
            try:
                manager.area_workspace(
                    "demoarea",
                    session_id=session_id,
                    runtime_id="runtime_subagent_x",
                    parent_runtime_id=session.main_runtime_id,
                    session_workspace=session.workspace,
                )
            except ModuleError as exc:
                assert "must be inside" in str(exc)
            else:
                raise AssertionError("a module area workspace escaped its data directory")
            finally:
                manager._area_contributions["demoarea"] = original
        finally:
            bus.close_input()
            loop.join(timeout=5.0)
    print("module area delegation, desk workspace, guard, end hook, and admission: ok")


def main() -> int:
    old_backend = os.environ.get("AIIX_MODEL_BACKEND")
    os.environ["AIIX_MODEL_BACKEND"] = "mock"
    try:
        check_registrar_rules()
        check_live_area()
    finally:
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend
    print("module area checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
