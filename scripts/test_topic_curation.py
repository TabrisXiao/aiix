"""Exercise the curation sweep, candidate-memory promotion, and topic replay."""

from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.config.topic_context import TopicContextSettings
from aiix.domain.context_graph import ContextGraph
from aiix.domain.topics import TopicSummary
from aiix.orchestration.topic_service import TopicService
from aiix.runtime.model_gateway import ModelResponse
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.runtime.topic_replay import TopicReplayScript
from aiix_test.mock_agent import MockAgent
from aiix_test.replay_producer import ReplayProducer


class ScriptedGateway:
    """Serve scripted internal JSON and scripted assistant replies."""

    def __init__(self) -> None:
        self.internal: list[object] = []
        self.replies: list[str] = []
        self.contexts: list[object] = []

    def start(self) -> None:
        return None

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        payload = self.internal.pop(0) if self.internal else {"action": "continue"}
        return ModelResponse(content=json.dumps(payload))

    def complete_context(self, context) -> ModelResponse:
        self.contexts.append(context)
        return ModelResponse(content=self.replies.pop(0) if self.replies else "ok")

    def complete(self, messages, tools, system_prompt=None, model=None, secret_name=None):
        raise AssertionError("unused")


def _app(root: Path, gateway: ScriptedGateway):
    return build_application(
        data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway()
    )


def _aged(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _test_sweep_archives_only_spent_topics(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _app(root / "sweep", gateway)
    settings = TopicContextSettings.from_dict(
        {"prune": {"keep_min_topics": 1, "min_age_hours": 24, "min_score": 0.2}}
    )
    topics = TopicService(app.session_service, settings)
    session = app.session_service.create_session(
        title="Curation", session_config={"engine": "topic_context_engine"}
    )
    session_id = session.session_id
    topics.ensure_seeded(session_id, title="Live topic", abstract="Ongoing.")
    live = str(topics.get_state(session_id).focus_id)

    for index in range(4):
        app.session_service.save_message(
            session_id=session_id,
            runtime_id=session.main_runtime_id,
            role="user",
            origin="user",
            content=f"message {index}",
        )
        topics.apply_pivot(
            session_id,
            title=f"Spent topic {index}",
            abstract="Finished work.",
            summary=TopicSummary(goal="G", approach="A", results="R"),
            completion="done",
        )
    state = topics.get_state(session_id)
    spent = [
        node.node_id
        for node in state.topics()
        if node.title.startswith("Spent topic")
    ]

    def age(state: ContextGraph, record) -> None:
        for topic_id in spent:
            state.nodes[topic_id].updated_at = _aged(100)
        # One spent topic keeps a rejected direction; it must survive as a line.
        state.nodes[spent[0]].exclusion_note = "Rejected the queue-based design."
        # Another is still referenced often enough to keep its index entry.
        state.nodes[spent[1]].stats.weighted_reference_score = 5.0
        state.decisions.clear()

    app.session_service.mutate_context_graph(session_id, age)

    topics.sweep(session_id)
    state = topics.get_state(session_id)
    assert state.nodes[live].status != "archived", "the active topic is never archived"
    assert state.nodes[spent[1]].status == "folded", "a well-referenced topic is kept"
    archived = [
        node.node_id for node in state.topics() if node.status == "archived"
    ]
    assert spent[0] in archived and spent[2] in archived

    # Archived topics vanish from the index but keep their segments and summaries,
    # and stay reachable by explicit id (T6: folding is lossless).
    record = app.session_service.get_session(session_id)
    entries, archived_count = topics.index_entries(record)
    assert archived_count == len(archived)
    assert spent[0] not in {node.node_id for node in entries}
    assert state.nodes[spent[0]].exclusion_note
    assert state.nodes[spent[0]].summary.results == "R"

    # Structural edges are exempt from decay and never dropped.
    topics.sweep(session_id)
    assert all(
        edge.strength == 1.0 for edge in topics.get_state(session_id).edges
        if edge.structural
    )


def _test_candidate_memory_promotion(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _app(root / "promote", gateway)
    topics = app.topic_service
    session = app.session_service.create_session(
        title="Memory", session_config={"engine": "topic_context_engine"}
    )
    session_id = session.session_id
    topics.ensure_seeded(session_id, title="Preferences", abstract="Work.")
    folding = str(topics.get_state(session_id).focus_id)

    topics.apply_pivot(
        session_id,
        title="Next",
        abstract="More work.",
        summary=TopicSummary(goal="G", approach="A", results="R"),
        fold_fields={"candidate_memories": [
            {"content": "Prefers explicit batch sizes.", "kind": "preference"},
            {"content": "Runs the suite before every commit.", "kind": "behavior"},
        ]},
    )
    def pending():
        owned = topics.get_state(session_id).nodes[folding].attachments.modules["memory"]
        key = next(k for k in owned if k.startswith("fold:"))
        return key, owned[key]["candidate_memories"]

    key, candidates = pending()
    assert len(candidates) == 2
    assert all(item["status"] == "candidate" for item in candidates)
    memory = app.module_manager._loaded["memory"].instance
    assert memory.store.list_items("behavior") == []
    assert memory.conversations.promote_candidates(session_id, folding, key) == 0
    assert len(pending()[1]) == 2
    assert memory.store.claim(session_id)
    gateway.internal.extend({"action": "add", "item": {"text": item["content"]}}
                            for item in candidates)
    assert memory.conversations.promote_candidates(session_id, folding, key) == 2
    # Preferences and behaviors about the agent's conduct land in behavior memory.
    stored = [item.text for item in app.module_manager._loaded["memory"].instance.store.list_items("behavior")]
    assert sorted(stored) == [
        "Prefers explicit batch sizes.",
        "Runs the suite before every commit.",
    ]
    app.module_manager._loaded["memory"].instance.store.release()
    assert all(item["status"] == "promoted" for item in pending()[1])
    # Promotion is idempotent.
    assert memory.conversations.promote_candidates(session_id, folding, key) == 0
    app.stop()


def _test_replay_reproduces_transitions(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _app(root / "record", gateway)
    session = app.session_service.create_session(
        title="Recorded", session_config={"engine": "topic_context_engine"}
    )
    session_id = session.session_id
    app.topic_service.ensure_seeded(
        session_id, title="Data pipeline", abstract="Ingestion."
    )
    topic_a = str(app.topic_service.get_state(session_id).focus_id)

    def turn(message: str, signature: str) -> None:
        record = app.session_service.get_session(session_id)
        engine = app.main_agent_runtime_factory(record)
        engine.run_message(
            session_id=session_id,
            user_message=message,
            runtime_id=record.main_runtime_id,
            turn_signature=signature,
        )
        engine.stop()

    gateway.replies = ["Batches of 500."]
    turn("how should the pipeline batch its records?", "sig_1")

    gateway.internal = [
        {
            "action": "pivot",
            "new_topic": {"title": "Schema validation", "abstract": "Validation choice."},
            "related": [{"topic_id": topic_a, "kind": "subtask_of"}],
            "confidence": 0.8,
        },
        {
            "goal": "Choose batching.",
            "approach": "Sized against the limit.",
            "results": "Batches of 500.",
            "completion": "in_progress",
        },
    ]
    gateway.replies = ["Separate topic for validation."]
    turn("separate question: which validation library should we use?", "sig_2")

    gateway.internal = [
        {"action": "return", "target_topic_id": topic_a, "confidence": 0.9},
        {
            "goal": "Choose a validation library.",
            "approach": "Compared two options.",
            "results": "pydantic chosen.",
            "completion": "done",
        },
    ]
    gateway.replies = ["Back on batching."]
    turn("ok, back to the batching work please", "sig_3")

    recorded = app.session_service.get_session(session_id)
    case = ReplayProducer.from_session(recorded, "topic-replay")
    assert "context_graph" in case
    assert case["session"]["config"]["engine"] == "topic_context_engine"
    assert [item["action"] for item in case["context_graph"]["decisions"]] == [
        "continue",
        "pivot",
        "return",
    ]

    # The script answers the internal stages from the recording alone: the router
    # replays the transitions in order, and the fold prompts replay the summaries.
    script = TopicReplayScript(case["context_graph"])
    assert script.enabled
    router = script.stage_for(_prompt("internal/topic_router"))
    assert router == "internal/topic_router"
    assert script.stage_for("some other system prompt") is None

    replayed = [
        json.loads(script.respond(router, "New user message:\nanything"))
        for _ in range(3)
    ]
    assert [item["action"] for item in replayed] == ["continue", "pivot", "return"]
    assert replayed[1]["new_topic"]["title"] == "Schema validation"
    assert replayed[1]["related"][0]["topic_id"] == topic_a
    assert replayed[2]["target_topic_id"] == topic_a
    # A recorded transition already cleared the floor; replaying its own confidence
    # would let a boundary case be downgraded on the way back in.
    assert replayed[2]["confidence"] == 1.0
    # Past the recording the script continues rather than inventing a transition.
    assert json.loads(script.respond(router, "x"))["action"] == "continue"

    close = json.loads(
        script.respond("internal/topic_close", "Topic: Schema validation\nAbstract: x")
    )
    assert close["results"] == "pydantic chosen."
    assert close["completion"] == "done"

    # The replay gateway refuses an internal call it has no recording for, rather
    # than inventing one.
    mock = MockAgent(case)
    assert json.loads(
        mock.complete_for_session({}, [_message("New user message:\nx")], [],
                                  _prompt("internal/topic_router")).content
    )["action"] == "continue"
    try:
        mock.complete_for_session({}, [_message("x")], [], "unrecorded prompt")
    except ValueError as error:
        assert "no recorded answer" in str(error)
    else:  # pragma: no cover - defensive
        raise AssertionError("An unrecorded internal call must be refused.")
    mock.stop()

    # A linear recording carries no topics section and no topic answers.
    linear = app.session_service.create_session(title="Linear")
    linear_case = ReplayProducer.from_session(
        app.session_service.get_session(linear.session_id), "linear-replay"
    )
    assert "context_graph" not in linear_case
    assert not TopicReplayScript(linear_case.get("context_graph")).enabled


def _prompt(name: str) -> str:
    from aiix.config.prompt_collection import PromptCollection

    return PromptCollection().assemble_prompt_chain([name])


def _message(content: str):
    from aiix.runtime.model_gateway import ModelMessage

    return ModelMessage(role="user", content=content)


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_sweep_archives_only_spent_topics(root)
        _test_candidate_memory_promotion(root)
        _test_replay_reproduces_transitions(root)
    print("topic curation sweep, candidate promotion, and replay determinism: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
