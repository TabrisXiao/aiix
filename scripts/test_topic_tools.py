"""Exercise context_expand / topic_close / topic_return and the mid-turn rebuild."""

from __future__ import annotations

import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.domain.topics import TopicSummary
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall
from aiix.runtime.tool_gateway import ToolGateway
from aiix.runtime.tool_registry import ToolExecutionContext
from aiix.runtime.topic_context import TOPIC_FRAME_MARKER
from aiix.runtime.topic_tools import build_topic_tools


class DirectToolGateway(ToolGateway):
    """Execute tools in-process so the loop's tool boundary is exercised."""

    def __init__(self, registry_holder: dict[str, object]) -> None:
        self._holder = registry_holder

    def execute(
        self,
        exec_request,
        *,
        conduit=None,
        event_sink=None,
        session_config=None,
        cancellation=None,
    ):
        request = exec_request
        registry = self._holder["registry"]
        return registry.call(
            request.tool_name,
            dict(request.arguments),
            ToolExecutionContext(
                signature=request.signature,
                session_id=request.session_id,
                turn_signature=request.turn_signature,
                workspace=request.workspace,
                runtime_id=request.source_runtime_id,
            ),
        )


class ScriptedGateway:
    """Drive the main loop with scripted tool calls and internal JSON."""

    def __init__(self) -> None:
        self.internal: list[dict[str, object]] = []
        self.turns: list[object] = []
        self.contexts: list[object] = []

    def start(self) -> None:
        return None

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        import json

        payload = self.internal.pop(0) if self.internal else {"action": "continue"}
        return ModelResponse(content=json.dumps(payload))

    def complete_context(self, context) -> ModelResponse:
        self.contexts.append(context)
        return self.turns.pop(0) if self.turns else ModelResponse(content="done")

    def complete(self, messages, tools, system_prompt=None, model=None, secret_name=None):
        raise AssertionError("unused")


def _application(root: Path, gateway: ScriptedGateway):
    holder: dict[str, object] = {}
    app = build_application(
        data_root=root,
        model_gateway=gateway,
        tool_gateway=DirectToolGateway(holder),
    )
    holder["registry"] = app.exec_tool_registry
    return app


def _topic_session(app, title: str = "Topics") -> str:
    session = app.session_service.create_session(
        title=title, session_config={"engine": "topic_context_engine"}
    )
    app.topic_service.ensure_seeded(
        session.session_id, title=title, abstract="The opening work."
    )
    return session.session_id


def _context(
    session_id: str,
    signature: str = "sig_turn",
    *,
    direct: bool = False,
) -> ToolExecutionContext:
    """Build a tool context; `direct` marks an interface-originated call."""

    return ToolExecutionContext(
        signature="sig_tool",
        session_id=session_id,
        turn_signature=signature,
        command_call_id="cmd_direct" if direct else None,
    )


def _test_tool_surface(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "surface", gateway)
    names = {definition.name for definition in app.exec_tool_registry.list_definitions()}
    assert {"context_expand", "topic_close", "topic_return"} <= names
    for definition, _ in build_topic_tools(app.topic_service):
        assert definition.runtime_kind == "shell_execution"
        assert definition.tool_group == "local"
        assert definition.direct_callable is True
        assert definition.requires_confirmation is False
    main_names = {
        definition.name
        for definition in app.agent_tool_registries[0].list_definitions()
    }
    assert {"context_expand", "topic_close", "topic_return"} <= main_names


def _test_expand_returns_summary_and_thread(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "expand", gateway)
    session_id = _topic_session(app)
    sessions = app.session_service
    session = sessions.get_session(session_id)
    sessions.save_message(
        session_id=session_id,
        runtime_id=session.main_runtime_id,
        role="user",
        origin="user",
        content="the folded question",
    )
    folded = str(app.topic_service.get_state(session_id).focus_id)
    app.topic_service.apply_pivot(
        session_id,
        title="Second",
        abstract="Different work.",
        summary=TopicSummary(goal="G", approach="A", results="R"),
        completion="done",
    )

    registry = app.exec_tool_registry
    result = registry.call(
        "context_expand",
        {"node_id": folded, "reason": "need the earlier decision"},
        _context(session_id),
    )
    assert result.success
    assert result.output["summary"]["results"] == "R"
    assert "the folded question" in [
        item["content"] for item in result.output["thread"]
    ]
    state = app.topic_service.get_state(session_id)
    assert state.nodes[folded].stats.expansion_count == 1
    entry = state.nodes[folded].usage_log[-1]
    assert entry.event == "expand"
    assert entry.trigger == "need the earlier decision"
    assert entry.used is None

    missing = registry.call(
        "context_expand", {"node_id": "top_nope", "reason": "x"}, _context(session_id)
    )
    assert not missing.success and "Unknown context node" in str(missing.error)
    root_node = registry.call(
        "context_expand", {"node_id": "prompt", "reason": "x"}, _context(session_id)
    )
    assert not root_node.success, "the prompt root is not an expandable node"


def _test_close_and_return_move_the_frame(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "move", gateway)
    session_id = _topic_session(app)
    first = str(app.topic_service.get_state(session_id).focus_id)
    registry = app.exec_tool_registry

    closed = registry.call(
        "topic_close",
        {
            "summary": {"goal": "G", "approach": "A", "results": "R"},
            "completion": "done",
            "exclusion_note": "Rejected the queue-based design.",
            "candidate_memories": [
                {"content": "Wants short summaries.", "kind": "preference"}
            ],
        },
        _context(session_id, direct=True),
    )
    assert closed.success
    assert closed.output[TOPIC_FRAME_MARKER]["action"] == "close"
    assert closed.output[TOPIC_FRAME_MARKER]["closed_topic_id"] == first
    # The transcript projection stays concise; the staging payload is not model text.
    assert TOPIC_FRAME_MARKER not in closed.to_agent_dict()
    assert closed.to_agent_dict()["closed_topic_id"] == first
    state = app.topic_service.get_state(session_id)
    assert state.nodes[first].status == "folded"
    assert state.nodes[first].completion == "done"
    assert state.nodes[first].exclusion_note == "Rejected the queue-based design."
    owned = state.nodes[first].attachments.modules["memory"]
    fold = next(v for k, v in owned.items() if k.startswith("fold:"))
    assert fold["candidate_memories"][0]["content"] == "Wants short summaries."
    fresh = str(state.focus_id)
    assert fresh != first

    resumed = registry.call(
        "topic_return", {"topic_id": first}, _context(session_id, direct=True)
    )
    assert resumed.success
    assert resumed.output[TOPIC_FRAME_MARKER]["action"] == "return"
    state = app.topic_service.get_state(session_id)
    assert state.focus_id == first
    assert state.nodes[fresh].status == "folded"

    rejected = registry.call("topic_close", {}, _context(session_id, direct=True))
    assert not rejected.success and "requires a summary" in str(rejected.error)

    # Inside a turn the handler only stages: the engine applies it after the tool
    # batch commits, so a call with no command_call_id must not move the graph.
    before = str(app.topic_service.get_state(session_id).focus_id)
    staged = registry.call(
        "topic_close",
        {"summary": {"goal": "G", "approach": "A", "results": "R"}},
        _context(session_id),
    )
    assert staged.success
    assert app.topic_service.get_state(session_id).focus_id == before


def _test_midturn_transition_rebuilds_the_thread(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "midturn", gateway)
    session_id = _topic_session(app, "Original topic")
    session = app.session_service.get_session(session_id)
    first = str(app.topic_service.get_state(session_id).focus_id)

    gateway.turns = [
        ModelResponse(
            content="Wrapping this up.",
            tool_calls=[
                RequestedToolCall(
                    id="sig_close",
                    name="topic_close",
                    arguments={
                        "summary": {
                            "goal": "Finish the opening work.",
                            "approach": "Worked it through.",
                            "results": "Settled on the direct approach.",
                        },
                        "completion": "done",
                    },
                )
            ],
        ),
        ModelResponse(content="Starting fresh."),
    ]
    engine = app.main_agent_runtime_factory(session)
    engine.run_message(
        session_id=session_id,
        user_message="please wrap up this topic and start a new one",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_turn",
    )
    engine.stop()

    state = app.topic_service.get_state(session_id)
    assert state.nodes[first].status == "folded"
    assert state.focus_id != first

    # The second inference must see the *new* topic's thread: the tool call and its
    # result stayed, complete, in the folded segment.
    second = gateway.contexts[-1]
    texts = [message.content for message in second.messages]
    assert "please wrap up this topic and start a new one" not in texts
    assert not [message for message in second.messages if message.tool_calls]
    assert not [message for message in second.messages if message.kind == "tool_result"]

    session = app.session_service.get_session(session_id)
    folded_thread = app.topic_service.thread_records(session, first)
    kinds = [record.kind for record in folded_thread]
    assert "tool_result" in kinds
    assert app.topic_service.uncovered_indices(session) == []


def _test_use_attribution(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "attribution", gateway)
    session_id = _topic_session(app, "Schema validation")
    session = app.session_service.get_session(session_id)
    folded = str(app.topic_service.get_state(session_id).focus_id)
    app.topic_service.apply_pivot(
        session_id,
        title="Deployment",
        abstract="Rollout planning.",
        summary=TopicSummary(goal="G", approach="A", results="R"),
    )

    gateway.turns = [
        ModelResponse(
            content="Checking the earlier decision.",
            tool_calls=[
                RequestedToolCall(
                    id="sig_expand",
                    name="context_expand",
                    arguments={"node_id": folded, "reason": "need the library choice"},
                )
            ],
        ),
        ModelResponse(content="Reusing the schema validation choice from before."),
    ]
    engine = app.main_agent_runtime_factory(session)
    engine.run_message(
        session_id=session_id,
        user_message="does the rollout need the validation library too?",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_turn",
    )
    engine.stop()

    state = app.topic_service.get_state(session_id)
    node = state.nodes[folded]
    entry = next(item for item in node.usage_log if item.event == "expand")
    assert entry.used is True
    assert node.stats.weighted_reference_score > 0.0
    active_id = str(state.focus_id)
    assert state.edge(active_id, folded, "relates_to") is not None


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_tool_surface(root)
        _test_expand_returns_summary_and_thread(root)
        _test_close_and_return_move_the_frame(root)
        _test_midturn_transition_rebuilds_the_thread(root)
        _test_use_attribution(root)
    print("topic tools, mid-turn frame rebuild, and use-attribution: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
