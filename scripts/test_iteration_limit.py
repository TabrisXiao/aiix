"""Verify the self-checked iteration limit for main agents and subagents.

- iteration-limit evidence detects repeated identical calls and failure streaks;
- at its cap an agent gets one self-check inference that offers only
  `request_more_iterations`; that request always asks the user, carrying the agent's
  reason and the system's evidence;
- approval adds the cap again and the same turn continues, with no limit on how many
  times it asks; rejection ends the turn as `iteration_limit`, never as a failure;
- a subagent whose evidence looks stuck is not asked: it stops at once with an
  `iteration_limit` result and its parent takes over;
- the budget request never appears in an ordinary inference.
"""

from __future__ import annotations

import dataclasses
import faulthandler
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix.config.agent_areas import AgentAreaRegistry  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage  # noqa: E402
from aiix.runtime.iteration_limit import (  # noqa: E402
    REQUEST_MORE_ITERATIONS_NAME,
    ToolTraceEntry,
    build_iteration_limit_report,
)
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall  # noqa: E402
from aiix_interface import EventBus, GatewayClient, InterfaceConfig  # noqa: E402
from aiix_interface.secrets import InMemorySecretStore  # noqa: E402

SUBAGENT_CAP = 3
_ECHO = "echo step"
_FINAL = (
    "CRITICAL STEPS:\n- counted past the limit\n\nRESULT:\nFinished the count.\n\n"
    "REFERENCES:\n- None (conceptual task)\n\nCONFIDENCE: 0.9"
)


def _shell(call_id: str, command: str) -> RequestedToolCall:
    return RequestedToolCall(id=call_id, name="shell_command", arguments={"command": command})


def _request(call_id: str) -> RequestedToolCall:
    return RequestedToolCall(
        id=call_id,
        name=REQUEST_MORE_ITERATIONS_NAME,
        arguments={"reason": "each step makes progress", "remaining_work": "a few steps"},
    )


def _is_self_check(context) -> bool:
    return {tool.name for tool in context.tools} == {REQUEST_MORE_ITERATIONS_NAME}


class MainGateway:
    """A main agent that keeps working, asks at each self-check, then finishes."""

    def __init__(self, requests: int) -> None:
        self.requests_left = requests
        self.calls = 0
        self.self_checks = 0

    def complete_context(self, context):
        self.calls += 1
        if _is_self_check(context):
            self.self_checks += 1
            if self.requests_left > 0:
                self.requests_left -= 1
                return ModelResponse(
                    content="Progressing; asking for more budget.",
                    tool_calls=[_request(f"main_request_{self.self_checks}")],
                )
            return ModelResponse(content="Done enough: here is my final answer.")
        assert REQUEST_MORE_ITERATIONS_NAME not in {tool.name for tool in context.tools}
        return ModelResponse(
            content="Still going.",
            tool_calls=[RequestedToolCall(id=f"main_call_{self.calls}", name="aiix_guide", arguments={})],
        )


class DelegatingGateway:
    """A parent that delegates once; the child is healthy or stuck."""

    def __init__(self, stuck: bool) -> None:
        self.stuck = stuck
        self.child_self_checks = 0
        self.child_calls = 0

    def complete_context(self, context):
        if context.origin.parent_runtime_id is not None:
            return self._child(context)
        completions = [
            json.loads(message.content[len("Subagent completion:"):])
            for message in context.messages
            if message.origin == "subagent"
            and message.content.startswith("Subagent completion:")
        ]
        if completions:
            return ModelResponse(content=f"Parent saw child result: {completions[-1]['result']}.")
        if any(message.name == "start_subagent" for message in context.messages):
            return ModelResponse(content="Waiting for the child.")
        return ModelResponse(
            content="Delegating.",
            tool_calls=[
                RequestedToolCall(
                    id="delegate_limit_test",
                    name="start_subagent",
                    arguments={
                        "area": "coder",
                        "task_name": "iteration limit test",
                        "task": "Run the steps.",
                    },
                )
            ],
        )

    def _child(self, context):
        if _is_self_check(context):
            self.child_self_checks += 1
            return ModelResponse(
                content="Still progressing.",
                tool_calls=[_request(f"child_request_{self.child_self_checks}")],
            )
        shell_results = [
            message
            for message in context.messages
            if message.kind == "tool_result" and message.name == "shell_command"
        ]
        if len(shell_results) > SUBAGENT_CAP:
            return ModelResponse(content=_FINAL)
        self.child_calls += 1
        command = _ECHO if self.stuck else f"echo step{len(shell_results)}"
        return ModelResponse(
            content=f"Step {len(shell_results)}.",
            tool_calls=[_shell(f"child_call_{self.child_calls}", command)],
        )


def _next(inbox, predicate, timeout: float = 20.0) -> PortPackage:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = inbox.poll(timeout=0.1)
        if isinstance(item, PortPackage) and predicate(item):
            return item
    raise AssertionError("timed out waiting for an event")


def _is(data_type):
    return lambda event: event.data_type is data_type


def _start(gateway, workspace: Path, config: dict | None = None):
    if config is not None:
        workspace.joinpath("config.json").write_text(json.dumps(config), encoding="utf-8")
    bus = EventBus()
    orchestrator, _bus = build_orchestrator(model_gateway=gateway, bus=bus)
    threading.Thread(target=orchestrator.run_forever, daemon=True).start()
    client = GatewayClient(
        InterfaceConfig.load(workspace=workspace),
        bus,
        secret_store=InMemorySecretStore(),
        core_tool_service=orchestrator,
    )
    client.attach()
    client.init_workspace()
    session_id = client.create_session(workspace=str(workspace))
    return orchestrator, client, session_id


def _budget_request(client) -> PortPackage:
    return _next(
        client.inbox,
        lambda event: event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
        and event.payload.tool_name == REQUEST_MORE_ITERATIONS_NAME,
    )


def _last_turn_status(orchestrator, session_id: str, runtime_id: str | None = None) -> str:
    session = orchestrator.context.session_service.get_session(session_id)
    agent = session.agents[runtime_id or session.main_runtime_id]
    return agent.metadata["conversation_status"]["last_turn_status"]


def _test_evidence() -> None:
    repeated = [
        ToolTraceEntry.from_call("shell_command", {"command": "pytest"}, success=False, error="1 failed")
        for _ in range(4)
    ]
    report = build_iteration_limit_report(repeated, iterations=4, last_agent_text="retrying")
    assert report.looks_stuck
    assert report.failure_streak == 4
    assert report.repeated_calls[0].count == 4
    assert report.repeated_calls[0].failures == 4
    assert "repeated 4x" in report.render_text()

    healthy = [
        ToolTraceEntry.from_call("shell_command", {"command": f"cat file{i}"}, success=True)
        for i in range(6)
    ]
    report = build_iteration_limit_report(healthy, iterations=6)
    assert not report.looks_stuck
    assert report.repeated_calls == ()
    assert report.to_dict()["tool_calls"] == 6


def _test_main_agent_asks_repeatedly() -> None:
    """Two approved requests in one turn, then the self-check finishes the turn."""

    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = MainGateway(requests=2)
        orchestrator, client, session_id = _start(
            gateway, Path(temp_dir), {"core": {"agent": {"max_iterations": 2}}}
        )
        try:
            signature = client.send_message("keep working")
            for _ in range(2):
                requested = _budget_request(client)
                assert requested.payload.requires_confirmation is True
                arguments = requested.payload.arguments
                assert arguments["reason"] == "each step makes progress"
                assert arguments["extra_iterations"] == 2
                assert "Iterations used: " in arguments["evidence"]
                client.confirm_tool(requested.payload.signature, "approve")
            response = _next(
                client.inbox,
                lambda event: event.signature == signature
                and event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE,
            )
            assert response.payload.content == "Done enough: here is my final answer."
            # 2 work + check, 2 work + check, 2 work + final check.
            assert gateway.calls == 9, gateway.calls
            assert gateway.self_checks == 3
            assert _last_turn_status(orchestrator, session_id) == "completed"
        finally:
            orchestrator.shutdown()


def _test_main_agent_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = MainGateway(requests=1)
        orchestrator, client, session_id = _start(
            gateway, Path(temp_dir), {"core": {"agent": {"max_iterations": 2}}}
        )
        try:
            signature = client.send_message("keep working")
            requested = _budget_request(client)
            client.confirm_tool(requested.payload.signature, "reject")
            response = _next(
                client.inbox,
                lambda event: event.signature == signature
                and event.data_type
                in {InterfaceEndpoint.PortDataType.RUN_RESPONSE, InterfaceEndpoint.PortDataType.ERROR},
            )
            assert response.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE, response
            assert "iteration limit" in response.payload.content
            assert gateway.calls == 3
            assert _last_turn_status(orchestrator, session_id) == "iteration_limit"
        finally:
            orchestrator.shutdown()


def _with_small_subagent_cap():
    original = AgentAreaRegistry._load_core_areas

    def patched(self):
        return [
            dataclasses.replace(area, max_iterations=SUBAGENT_CAP)
            if area.max_iterations is not None
            else area
            for area in original(self)
        ]

    AgentAreaRegistry._load_core_areas = patched
    return lambda: setattr(AgentAreaRegistry, "_load_core_areas", original)


def _test_healthy_subagent_asks_the_user() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = DelegatingGateway(stuck=False)
        orchestrator, client, session_id = _start(gateway, Path(temp_dir))
        try:
            client.send_message("delegate")
            requested = _budget_request(client)
            assert requested.payload.arguments["extra_iterations"] == SUBAGENT_CAP
            assert "looks stuck" not in requested.payload.arguments["evidence"].lower()
            child_id = requested.payload.runtime_id
            client.confirm_tool(requested.payload.signature, "approve")
            _next(
                client.inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED,
            )
            final = _next(
                client.inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                and "Parent saw child result" in (event.payload.content or ""),
            )
            assert "completed" in final.payload.content, final.payload.content
            assert gateway.child_self_checks == 1
            # The same child ran across the extension, in one transcript.
            child = orchestrator.context.session_service.get_agent(session_id, child_id)
            shell_results = [
                message
                for message in child.messages
                if message.kind == "tool_result" and message.name == "shell_command"
            ]
            assert len(shell_results) == SUBAGENT_CAP + 1, len(shell_results)
        finally:
            orchestrator.shutdown()


def _test_stuck_subagent_hands_back() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = DelegatingGateway(stuck=True)
        orchestrator, client, session_id = _start(gateway, Path(temp_dir))
        try:
            client.send_message("delegate")
            stopped = _next(
                client.inbox, _is(InterfaceEndpoint.PortDataType.SUBAGENT_ITERATION_LIMIT)
            )
            assert stopped.payload.looks_stuck is True
            final = _next(
                client.inbox,
                lambda event: event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                and "Parent saw child result" in (event.payload.content or ""),
            )
            assert "iteration_limit" in final.payload.content, final.payload.content
            # Stuck: no self-check, no question for the user.
            assert gateway.child_self_checks == 0
            assert gateway.child_calls == SUBAGENT_CAP
            child_id = stopped.payload.subagent_runtime_id
            assert _last_turn_status(orchestrator, session_id, child_id) == "iteration_limit"
            session = orchestrator.context.session_service.get_session(session_id)
            node = session.agents[session.main_runtime_id].context_graph.nodes[child_id]
            assert node.status == "iteration_limit", node.status
            parent_inputs = [
                message.content
                for message in session.agents[session.main_runtime_id].messages
                if message.origin == "subagent"
            ]
            assert any("looked stuck" in text for text in parent_inputs)
        finally:
            orchestrator.shutdown()


def main() -> int:
    faulthandler.dump_traceback_later(180, exit=True)
    _test_evidence()
    _test_main_agent_asks_repeatedly()
    _test_main_agent_rejected()
    restore = _with_small_subagent_cap()
    try:
        _test_healthy_subagent_asks_the_user()
        _test_stuck_subagent_hands_back()
    finally:
        restore()
    print("iteration limit tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
