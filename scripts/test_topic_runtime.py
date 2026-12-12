"""Exercise the topic engine: classification, thread filtering, and frame blocks."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.config.topic_context import TopicContextSettings
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.runtime.model_gateway import ModelResponse
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.runtime.topic_agent import TopicAgentRuntime


class ScriptedGateway:
    """Answer internal topic calls from a script and the main loop from a queue."""

    def __init__(self) -> None:
        self.internal: list[dict[str, object]] = []
        self.replies: list[str] = []
        self.contexts: list[ContextSnapshot] = []
        self.internal_prompts: list[str] = []

    def start(self) -> None:
        return None

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        self.internal_prompts.append(messages[-1].content if messages else "")
        payload = self.internal.pop(0) if self.internal else {"action": "continue"}
        if payload == "boom":
            raise RuntimeError("the internal model is unavailable")
        return ModelResponse(
            content=json.dumps(payload)
        )

    def complete_context(self, context: ContextSnapshot) -> ModelResponse:
        self.contexts.append(context)
        text = self.replies.pop(0) if self.replies else "acknowledged"
        return ModelResponse(content=text)

    def complete(self, messages, tools, system_prompt=None, model=None, secret_name=None):
        raise AssertionError("The topic engine must not use the untargeted path.")


def _application(root: Path, gateway: ScriptedGateway):
    return build_application(
        data_root=root,
        model_gateway=gateway,
        tool_gateway=DisabledToolGateway(),
    )


def _run(context, gateway, session_id, message, signature) -> None:
    session = context.session_service.get_session(session_id)
    engine = context.main_agent_runtime_factory(session)
    engine.run_message(
        session_id=session_id,
        user_message=message,
        runtime_id=session.main_runtime_id,
        turn_signature=signature,
    )
    engine.stop()


def _blocks(context_snapshot, kind: str) -> list[str]:
    return [
        block.content
        for block in context_snapshot.system_parts()
        if block.kind == kind
    ]


def _test_engine_selection(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "selection", gateway)
    linear = app.session_service.create_session(title="Linear")
    topic = app.session_service.create_session(
        title="Topic", session_config={"engine": "topic_context_engine"}
    )
    linear_engine = app.main_agent_runtime_factory(linear)
    topic_engine = app.main_agent_runtime_factory(topic)
    assert not isinstance(linear_engine, TopicAgentRuntime)
    assert isinstance(topic_engine, TopicAgentRuntime)
    linear_engine.stop()
    topic_engine.stop()


def _test_linear_sessions_are_untouched(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "linear", gateway)
    session = app.session_service.create_session(title="Linear")
    gateway.replies = ["hello there"]
    _run(app, gateway, session.session_id, "first question", "sig_1")

    # A linear session runs the degenerate graph policy: one `top_root` topic that
    # never folds, so its thread is the whole transcript.
    graph = app.session_service.get_context_graph(session.session_id)
    assert graph is not None and [node.node_id for node in graph.topics()] == ["top_root"]
    snapshot = gateway.contexts[-1]
    assert snapshot.focus.node_id == "top_root"
    assert not [
        block for block in snapshot.system_parts() if block.kind.startswith("topic_")
    ]
    # No classifier inference is spent on a linear session.
    assert gateway.internal_prompts == []
    stored = app.session_service.get_session(session.session_id).to_dict()
    root_topic = stored["agents"][stored["main_runtime_id"]]["context_graph"]["nodes"]["top_root"]
    assert root_topic["payload"]["origin"] == "root"


def _test_continue_pivot_and_thread_filtering(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "pivot", gateway)
    session = app.session_service.create_session(
        title="Data pipeline",
        session_config={"engine": "topic_context_engine", "agent_area": "software_engineering"},
    )
    session_id = session.session_id
    app.topic_service.ensure_seeded(
        session_id, title="Data pipeline", abstract="Ingestion design."
    )
    topic_a = str(app.topic_service.get_state(session_id).focus_id)

    gateway.replies = ["Batching in groups of 500 works well."]
    _run(app, gateway, session_id, "how should ingestion batch records?", "sig_1")
    state = app.topic_service.get_state(session_id)
    assert state.decisions[-1].action == "continue"
    assert state.decisions[-1].source == "policy"

    # PIVOT: one close-summary call, then one classify call, then the response.
    gateway.internal = [
        {
            "action": "pivot",
            "new_topic": {
                "title": "Schema validation",
                "abstract": "Choosing a validation approach.",
            },
            "related": [{"topic_id": topic_a, "kind": "subtask_of"}],
            "confidence": 0.82,
        },
        {
            "goal": "Design record batching.",
            "approach": "Sized batches against the ingest limit.",
            "results": "Chose batches of 500.",
            "abstract": "Ingestion batching for the pipeline.",
            "completion": "done",
            "candidate_memories": [
                {"content": "Prefers explicit batch sizes.", "kind": "preference"}
            ],
        },
    ]
    gateway.replies = ["Starting a separate topic for schema validation."]
    _run(
        app,
        gateway,
        session_id,
        "separate question: which schema validation library should we use?",
        "sig_2",
    )

    state = app.topic_service.get_state(session_id)
    topic_b = str(state.focus_id)
    assert topic_b != topic_a
    assert state.nodes[topic_a].status == "folded"
    assert state.nodes[topic_a].summary.results == "Chose batches of 500."
    assert state.nodes[topic_a].completion == "done"
    owned = state.nodes[topic_a].attachments.modules["memory"]
    fold = next(v for k, v in owned.items() if k.startswith("fold:"))
    assert fold["candidate_memories"][0]["kind"] == "preference"
    assert state.edge(topic_b, topic_a, "subtask_of") is not None

    snapshot = gateway.contexts[-1]
    texts = [message.content for message in snapshot.messages]
    assert "separate question: which schema validation library should we use?" in texts
    assert "how should ingestion batch records?" not in texts
    assert "Batching in groups of 500 works well." not in texts

    index = _blocks(snapshot, "topic_index")
    guidance = _blocks(snapshot, "topic_guidance")
    assert index and topic_a in index[0]
    assert guidance and "pivoted" in guidance[0]
    assert "Open your reply with an explicit statement" in guidance[0]
    kinds = [block.kind for block in snapshot.system_parts()]
    assert kinds.index("behavior_guide") < kinds.index("topic_index")
    assert kinds.index("topic_index") < kinds.index("topic_guidance")

    # RETURN restores the full thread and carries B's results forward.
    gateway.internal = [
        {"action": "return", "target_topic_id": topic_a, "confidence": 0.91},
        {
            "goal": "Pick a validation library.",
            "approach": "Compared pydantic and jsonschema.",
            "results": "pydantic chosen for model reuse.",
            "abstract": "Schema validation choice.",
            "completion": "done",
        },
    ]
    gateway.replies = ["Back on the pipeline: batching stands at 500."]
    _run(app, gateway, session_id, "ok, back to the ingestion work", "sig_3")

    state = app.topic_service.get_state(session_id)
    assert state.focus_id == topic_a
    assert state.nodes[topic_a].stats.revisit_count == 1

    snapshot = gateway.contexts[-1]
    texts = [message.content for message in snapshot.messages]
    assert "how should ingestion batch records?" in texts
    assert "Batching in groups of 500 works well." in texts
    assert "ok, back to the ingestion work" in texts
    assert "separate question: which schema validation library should we use?" not in texts
    results = _blocks(snapshot, "topic_results")
    assert results and "pydantic chosen for model reuse." in results[0]
    assert _blocks(snapshot, "topic_guidance")[0].startswith("TOPIC CONTEXT: You just returned")


def _test_downgrade_and_failure_fallbacks(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "fallback", gateway)
    session = app.session_service.create_session(
        title="Pipeline", session_config={"engine": "topic_context_engine"}
    )
    session_id = session.session_id
    app.topic_service.ensure_seeded(session_id, title="Pipeline", abstract="Work.")
    app.topic_service.apply_pivot(
        session_id, title="Second", abstract="Another line of work.", summary=None
    )
    before = str(app.topic_service.get_state(session_id).focus_id)

    # Below the confidence floor: downgraded to CONTINUE with an explicit note.
    gateway.internal = [
        {
            "action": "pivot",
            "new_topic": {"title": "Maybe new", "abstract": "Unclear."},
            "confidence": 0.31,
        }
    ]
    gateway.replies = ["I am treating this as the same topic."]
    _run(app, gateway, session_id, "a long, ambiguous message " * 8, "sig_1")

    state = app.topic_service.get_state(session_id)
    assert state.focus_id == before
    decision = state.decisions[-1]
    assert decision.action == "continue" and decision.downgraded
    guidance = _blocks(gateway.contexts[-1], "topic_guidance")
    assert guidance and "signal was weak" in guidance[0]

    # A gateway failure degrades to CONTINUE rather than failing the turn (T4).
    gateway.internal = ["boom"]
    gateway.replies = ["still here"]
    _run(app, gateway, session_id, "another long ambiguous message " * 8, "sig_2")
    state = app.topic_service.get_state(session_id)
    assert state.focus_id == before
    assert state.decisions[-1].source == "heuristic"

    # An unknown return target is refused rather than applied.
    gateway.internal = [
        {"action": "return", "target_topic_id": "top_missing", "confidence": 0.99}
    ]
    gateway.replies = ["carrying on"]
    _run(app, gateway, session_id, "back to the thing we discussed " * 6, "sig_3")
    state = app.topic_service.get_state(session_id)
    assert state.focus_id == before
    assert state.decisions[-1].action == "continue"
    assert state.decisions[-1].downgraded


def _test_triage_seeds_first_topic(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "triage", gateway)
    session = app.session_service.create_session(
        title="New Session", session_config={"engine": "topic_context_engine"}
    )
    session_id = session.session_id
    assert app.topic_service.get_state(session_id) is None

    app.topic_service.ensure_seeded(
        session_id, title="Ingestion design", abstract="Seeded by triage.", origin="triage"
    )
    state = app.topic_service.get_state(session_id)
    node = state.nodes[str(state.focus_id)]
    assert node.origin == "triage" and node.title == "Ingestion design"

    # Seeding is idempotent: a second call must not create a second topic.
    app.topic_service.ensure_seeded(session_id, title="Ignored")
    assert len(app.topic_service.get_state(session_id).topics()) == 1


def _test_settings_come_from_the_workspace(root: Path) -> None:
    settings = TopicContextSettings.from_dict(
        {
            "confidence_floor": 0.8,
            "edge_weights": {"explicit": 0.7},
            "log_limits": {"decisions": 5},
        }
    )
    assert settings.confidence_floor == 0.8
    assert settings.edge_weights["explicit"] == 0.7
    assert settings.edge_weights["functional"] == 0.3
    assert settings.decision_log_limit == 5
    assert TopicContextSettings().classifier_model is None


def main() -> int:
    _test_settings_come_from_the_workspace(Path("."))
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_engine_selection(root)
        _test_linear_sessions_are_untouched(root)
        _test_continue_pivot_and_thread_filtering(root)
        _test_downgrade_and_failure_fallbacks(root)
        _test_triage_seeds_first_topic(root)
    print("topic engine selection, classification, thread filtering, frame blocks: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
