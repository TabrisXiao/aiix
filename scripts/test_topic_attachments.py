"""Exercise topic attachments: memory references (G7) and tool overlays (G6)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.domain.context_graph import GRAPH_CONTROL_TOOLS, effective_tool_names
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.domain.memory import KeyInfoMemory, TermMemory
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall
from aiix.runtime.tool_gateway import DisabledToolGateway


class ScriptedGateway:
    """Continue every classification and answer the main loop from a queue."""

    def __init__(self) -> None:
        self.turns: list[ModelResponse] = []
        self.contexts: list[ContextSnapshot] = []

    def start(self) -> None:
        return None

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        return ModelResponse(content=json.dumps({"action": "continue"}))

    def complete_context(self, context: ContextSnapshot) -> ModelResponse:
        self.contexts.append(context)
        return self.turns.pop(0) if self.turns else ModelResponse(content="done")

    def complete(self, *args, **kwargs):
        raise AssertionError("unused")


def _app(root: Path, gateway: ScriptedGateway):
    return build_application(
        data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway()
    )


def _run(app, session_id: str, message: str, signature: str) -> None:
    session = app.session_service.get_session(session_id)
    engine = app.main_agent_runtime_factory(session)
    engine.run_message(
        session_id=session_id,
        user_message=message,
        runtime_id=session.main_runtime_id,
        turn_signature=signature,
    )
    engine.stop()


def _topic_session(app) -> tuple[str, str]:
    session = app.session_service.create_session(
        title="Pipeline", session_config={"engine": "topic_context_engine"}
    )
    topic_id = app.topic_service.ensure_seeded(
        session.session_id, title="Ingestion pipeline", abstract="batch size tuning"
    )
    return session.session_id, topic_id


def _test_overlay_narrows_only() -> None:
    ceiling = ["shell_command", "shell_job_status", "context_expand", "topic_close", "topic_return"]
    assert effective_tool_names(ceiling, None) == ceiling
    narrowed = effective_tool_names(ceiling, ["shell_job_status", "apply_patch"])
    assert "shell_command" not in narrowed and "apply_patch" not in narrowed
    assert GRAPH_CONTROL_TOOLS <= set(narrowed), "graph-control tools always survive"


def _test_topic_memory(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _app(root / "memory", gateway)
    memory = app.memory_service
    session_id, topic_id = _topic_session(app)
    assert memory.claim(session_id)
    assert memory.register(session_id, KeyInfoMemory(text="Ingestion batch size is 500 rows."))
    assert memory.register(session_id, TermMemory(term="pipeline", means="the nightly ingestion job"))
    assert memory.register(session_id, KeyInfoMemory(text="The office printer is on floor 3."))
    _run(app, session_id, "what batch size do we use?", "sig_1")

    node = app.topic_service.get_state(session_id).topic(topic_id)
    keys = {ref.key for ref in node.attachments.memory_refs}
    assert keys and all("printer" not in key for key in keys), keys
    parts = [part for part in gateway.contexts[-1].graph if part.kind == "topic_memory"]
    assert parts and "500 rows" in parts[0].content and "printer" not in parts[0].content
    assert gateway.contexts[-1].project().system_prompt.endswith(parts[-1].content.strip())

    # An item evicted since attachment drops out instead of rendering stale text.
    stale = [(ref.memory_class, ref.key) for ref in node.attachments.memory_refs]
    app.topic_service.attach_topic_memory(session_id, topic_id, [("key_info", "no-such-key")])
    from aiix.inference_context import build_session_context_snapshots

    app.stop()
    dumped = build_session_context_snapshots(root / "memory", session_id)[0]
    assert not [part for part in dumped.graph if part.kind == "topic_memory"]
    app = _app(root / "memory", gateway)
    app.topic_service.attach_topic_memory(session_id, topic_id, stale)

    # A linear session never attaches topic memory: `top_root` is not a topic of work.
    linear = app.session_service.create_session(title="Linear")
    _run(app, linear.session_id, "what batch size do we use?", "sig_linear")
    assert not app.session_service.get_context_graph(linear.session_id).topic("top_root").attachments.memory_refs
    app.stop()


def _test_tool_overlay(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _app(root / "overlay", gateway)
    session_id, topic_id = _topic_session(app)
    app.topic_service.set_tool_overlay(session_id, topic_id, ["shell_job_status"])
    gateway.turns = [
        ModelResponse(
            content="Running it.",
            tool_calls=[RequestedToolCall(id="sig_hidden", name="shell_command", arguments={"command": "ls"})],
        ),
        ModelResponse(content="Understood, that tool is not available here."),
    ]
    _run(app, session_id, "list the files", "sig_1")

    advertised = {tool.name for tool in gateway.contexts[0].tools}
    assert "shell_command" not in advertised
    assert {"shell_job_status", "context_expand", "topic_close"} <= advertised
    agent = app.session_service.get_agent(session_id)
    result = next(m for m in agent.messages if m.kind == "tool_result" and m.name == "shell_command")
    assert "narrows the available tools" in result.content

    # Clearing the overlay restores the area's full ceiling.
    app.topic_service.set_tool_overlay(session_id, topic_id, None)
    _run(app, session_id, "again", "sig_2")
    assert "shell_command" in {tool.name for tool in gateway.contexts[-1].tools}
    view = gateway.contexts[-1].view
    assert view is not None and view.focus_id == topic_id
    app.stop()


def main() -> int:
    _test_overlay_narrows_only()
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_topic_memory(root)
        _test_tool_overlay(root)
    print("topic attachments: memory references and tool overlays: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
