"""Exercise the durable topic frame: schema, segments, transitions, and repair."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.config.session_config import SessionConfigManager
from aiix.config.topic_context import TopicContextSettings
from aiix.domain.models import SESSION_SCHEMA_VERSION, SessionRecord
from aiix.domain.context_graph import ContextGraph
from aiix.domain.topics import TopicSegment
from aiix.orchestration.session_service import SessionService
from aiix.orchestration.topic_service import (
    SubdivisionChild,
    TopicService,
    TopicSubdivisionError,
)
from aiix.security.secret_store import InMemorySecretStore
from aiix.storage.filesystem import FilesystemStorageProvider



def _graph_json(payload: dict) -> dict:
    """Return the main agent's serialized context graph inside a session payload."""

    return payload["agents"][payload["main_runtime_id"]]["context_graph"]

def _service(root: Path) -> tuple[SessionService, TopicService]:
    storage = FilesystemStorageProvider(root)
    storage.start()
    config_manager = SessionConfigManager(InMemorySecretStore())
    sessions = SessionService(
        storage=storage,
        config_manager=config_manager,
        workspace=str(root),
    )
    topics = TopicService(
        sessions,
        TopicContextSettings(
            subdivide_threshold_chars=200,
            prune=TopicContextSettings().prune,
        ),
    )
    return sessions, topics


def _topic_session(sessions: SessionService) -> str:
    session = sessions.create_session(
        title="Topic session",
        session_config={"engine": "topic_context_engine"},
    )
    return session.session_id


def _say(sessions: SessionService, session_id: str, text: str, role: str = "user") -> str:
    session = sessions.get_session(session_id)
    record = sessions.save_message(
        session_id=session_id,
        runtime_id=session.main_runtime_id,
        role=role,
        origin=role,
        content=text,
    )
    return record.sys.info_id


def _test_schema_roundtrip(root: Path) -> None:
    sessions, topics = _service(root / "schema")
    session_id = _topic_session(sessions)
    assert sessions.get_agent_engine(session_id) == "topic_context_engine"
    assert sessions.get_context_graph(session_id) is None

    topics.ensure_seeded(session_id, title="Pipeline", abstract="Ingestion design.")
    state = topics.get_state(session_id)
    assert state is not None and state.focus_id is not None
    first_id = state.focus_id

    raw = json.loads(
        json.dumps(sessions.get_session(session_id).to_dict())
    )
    assert raw["schema_version"] == SESSION_SCHEMA_VERSION == 12
    assert _graph_json(raw)["focus_id"] == first_id
    restored = SessionRecord.from_dict(raw)
    assert restored.main_context_graph() is not None
    assert restored.main_context_graph().nodes[first_id].origin == "triage"

    # A linear session runs the degenerate policy: one never-folding `top_root`.
    linear = sessions.create_session(title="Linear session")
    linear_graph = linear.main_context_graph()
    assert linear_graph is not None and linear_graph.focus_id == "top_root"


def _test_membership_is_assigned_on_save(root: Path) -> None:
    sessions, topics = _service(root / "membership")
    session_id = _topic_session(sessions)
    topics.ensure_seeded(session_id, title="Pipeline")
    first_id = str(topics.get_state(session_id).focus_id)

    _say(sessions, session_id, "design the ingestion step")
    session = sessions.get_session(session_id)
    # The heads-up plus the user message: the seed covered the transcript start and
    # the open segment resolves through the end.
    assert len(topics.thread_records(session, first_id)) == 2
    assert topics.uncovered_indices(session) == []

    # A child agent's message must never join a topic segment.
    child = sessions.create_agent(
        session_id,
        agent_area="software_engineering",
        parent_runtime_id=session.main_runtime_id,
    )
    sessions.save_message(
        session_id=session_id,
        runtime_id=child.runtime_id,
        role="user",
        origin="user",
        content="subagent brief",
    )
    session = sessions.get_session(session_id)
    assert len(topics.thread_records(session, first_id)) == 2


def _test_pivot_return_and_results(root: Path) -> None:
    sessions, topics = _service(root / "pivot")
    session_id = _topic_session(sessions)
    topics.ensure_seeded(session_id, title="Data pipeline", abstract="Ingestion design.")
    topic_a = str(topics.get_state(session_id).focus_id)
    _say(sessions, session_id, "how should ingestion batch records?")

    transition = topics.apply_pivot(
        session_id,
        title="Schema validation",
        abstract="Choosing a validation approach.",
        related=[{"topic_id": topic_a, "kind": "subtask_of"}],
        summary=None,
        turn_signature="sig_turn_1",
        confidence=0.82,
    )
    topic_b = transition.created_topic_id
    assert topic_b is not None and transition.previous_topic_id == topic_a
    _say(sessions, session_id, "compare pydantic and jsonschema")

    state = topics.get_state(session_id)
    assert state.nodes[topic_a].status == "folded"
    assert state.nodes[topic_a].open_segment is None
    assert state.focus_id == topic_b
    edge = state.edge(topic_b, topic_a, "subtask_of")
    assert edge is not None and edge.strength > 0.0

    session = sessions.get_session(session_id)
    thread_a = topics.thread_records(session, topic_a)
    thread_b = topics.thread_records(session, topic_b)
    assert [record.content for record in thread_b] == ["compare pydantic and jsonschema"]
    assert "how should ingestion batch records?" in [
        record.content for record in thread_a
    ]
    assert topics.uncovered_indices(session) == []

    from aiix.domain.topics import TopicSummary

    topics.apply_return(
        session_id,
        target_topic_id=topic_a,
        summary=TopicSummary(
            goal="Pick a validation approach.",
            approach="Compared pydantic and jsonschema.",
            results="pydantic chosen for model reuse.",
        ),
        completion="done",
        turn_signature="sig_turn_2",
        confidence=0.9,
    )
    state = topics.get_state(session_id)
    assert state.focus_id == topic_a
    assert state.nodes[topic_a].stats.revisit_count == 1
    assert state.nodes[topic_b].summary.results.startswith("pydantic chosen")
    assert state.nodes[topic_b].summary.revision == 1

    session = sessions.get_session(session_id)
    results = topics.recent_result_topics(session)
    assert [node.node_id for node in results] == [topic_b]

    _say(sessions, session_id, "back to batching then")
    session = sessions.get_session(session_id)
    restored = [record.content for record in topics.thread_records(session, topic_a)]
    assert "how should ingestion batch records?" in restored
    assert "back to batching then" in restored
    assert "compare pydantic and jsonschema" not in restored


def _test_rollback_salvages_membership(root: Path) -> None:
    sessions, topics = _service(root / "rollback")
    session_id = _topic_session(sessions)
    topics.ensure_seeded(session_id, title="Data pipeline")
    topic_a = str(topics.get_state(session_id).focus_id)
    _say(sessions, session_id, "design the ingestion step")

    pivot = topics.apply_pivot(
        session_id,
        title="Schema validation",
        abstract="Mistaken split.",
        turn_signature="sig_turn_1",
        confidence=0.6,
    )
    mistaken = str(pivot.created_topic_id)
    _say(sessions, session_id, "actually that is still the same thing")

    state = topics.get_state(session_id)
    assert mistaken in topics.rollback_candidates(state)

    topics.apply_rollback(
        session_id,
        mistaken_topic_id=mistaken,
        turn_signature="sig_turn_2",
        confidence=0.7,
    )
    state = topics.get_state(session_id)
    assert state.topic(mistaken) is None
    assert state.focus_id == topic_a
    assert not [
        edge for edge in state.edges if mistaken in {edge.source, edge.target}
    ]

    session = sessions.get_session(session_id)
    contents = [record.content for record in topics.thread_records(session, topic_a)]
    assert contents[-2:] == [
        "design the ingestion step",
        "actually that is still the same thing",
    ]
    assert topics.uncovered_indices(session) == []


def _test_crash_window_repairs(root: Path) -> None:
    sessions, topics = _service(root / "repair")
    session_id = _topic_session(sessions)
    topics.ensure_seeded(session_id, title="Data pipeline")
    topic_a = str(topics.get_state(session_id).focus_id)
    _say(sessions, session_id, "first message")

    # Rule 1: a crash between sealing the old node and creating the new one.
    def orphan(state: ContextGraph, session) -> None:
        state.nodes[topic_a].status = "folded"
        state.nodes[topic_a].segments[-1].last_info_id = (
            session.agents[session.main_runtime_id].messages[-1].sys.info_id
        )
        state.focus_id = None

    sessions.mutate_context_graph(session_id, orphan)
    assert topics.get_state(session_id).focus_node() is None
    topics.repair_on_hydrate(session_id)
    state = topics.get_state(session_id)
    assert state.focus_id == topic_a
    assert state.nodes[topic_a].status == "active"
    assert state.nodes[topic_a].open_segment is not None

    # Rule 2: an empty open segment is kept, not "fixed".
    session = sessions.get_session(session_id)
    assert session.main_context_graph().nodes[topic_a].open_segment.is_empty
    topics.repair_on_hydrate(session_id)
    assert topics.get_state(session_id).nodes[topic_a].open_segment.is_empty

    # Rule 3: messages written while no segment covered them are absorbed.
    def strip(state: ContextGraph, session) -> None:
        state.nodes[topic_a].segments = [TopicSegment()]

    _say(sessions, session_id, "second message")
    sessions.mutate_context_graph(session_id, strip)
    session = sessions.get_session(session_id)
    assert topics.uncovered_indices(session) == [0, 1, 2]
    topics.repair_on_hydrate(session_id)
    session = sessions.get_session(session_id)
    assert topics.uncovered_indices(session) == []
    assert len(topics.thread_records(session, topic_a)) == 3

    # An empty graph on a topic session is seeded rather than left broken.
    other = _topic_session(sessions)
    _say(sessions, other, "hello")
    topics.repair_on_hydrate(other)
    state = topics.get_state(other)
    assert state.focus_node() is not None
    assert state.nodes[str(state.focus_id)].origin == "recovery"


def _test_subdivision(root: Path) -> None:
    sessions, topics = _service(root / "subdivide")
    session_id = _topic_session(sessions)
    topics.ensure_seeded(session_id, title="Long topic")
    parent = str(topics.get_state(session_id).focus_id)
    info_ids = [_say(sessions, session_id, "x" * 80) for _ in range(4)]

    session = sessions.get_session(session_id)
    assert topics.is_oversized(session, parent)
    head = session.agents[session.main_runtime_id].messages[0].sys.info_id

    result = topics.apply_subdivision(
        session_id,
        parent_id=parent,
        children=[
            SubdivisionChild(
                label="c1",
                title="Earlier work",
                abstract="First half.",
                first_info_id=head,
                last_info_id=info_ids[1],
            ),
            SubdivisionChild(
                label="c2",
                title="Later work",
                abstract="Second half.",
                first_info_id=info_ids[2],
                last_info_id=info_ids[3],
            ),
        ],
        resume_label="c2",
        parent_abstract="The umbrella topic.",
        turn_signature="sig_turn_1",
    )
    state = topics.get_state(session_id)
    assert state.nodes[parent].status == "folded"
    assert state.nodes[parent].segments == []
    assert state.focus_id == result.resume_child_id
    assert len(result.child_ids) == 2
    for child_id in result.child_ids:
        edge = state.edge(child_id, parent, "subtask_of")
        assert edge is not None and edge.structural and edge.strength == 1.0
        assert state.nodes[child_id].summary.stale

    session = sessions.get_session(session_id)
    assert topics.uncovered_indices(session) == []
    tail_child = result.resume_child_id
    assert len(topics.thread_records(session, tail_child)) == 2
    _say(sessions, session_id, "more work")
    session = sessions.get_session(session_id)
    assert len(topics.thread_records(session, tail_child)) == 3

    decision = topics.get_state(session_id).decisions[-1]
    assert decision.action == "subdivide"
    assert decision.partition is not None
    assert decision.partition["parent"] == parent

    # A partition that does not cover the parent's span is refused (T4 fallback).
    try:
        topics.apply_subdivision(
            session_id,
            parent_id=tail_child,
            children=[
                SubdivisionChild(
                    label="a",
                    title="A",
                    abstract="",
                    first_info_id=info_ids[2],
                    last_info_id=info_ids[2],
                ),
                SubdivisionChild(
                    label="b",
                    title="B",
                    abstract="",
                    first_info_id=info_ids[3],
                    last_info_id=info_ids[3],
                ),
            ],
            resume_label="b",
        )
    except TopicSubdivisionError:
        pass
    else:  # pragma: no cover - defensive
        raise AssertionError("An incomplete partition must be refused.")


def _test_invalid_records_are_rejected(root: Path) -> None:
    sessions, topics = _service(root / "invalid")
    session_id = _topic_session(sessions)
    topics.ensure_seeded(session_id, title="Pipeline")
    _say(sessions, session_id, "hello")
    payload = sessions.get_session(session_id).to_dict()
    topic_id = _graph_json(payload)["focus_id"]

    broken = json.loads(json.dumps(payload))
    _graph_json(broken)["nodes"][topic_id]["payload"]["segments"] = [
        {"first_info_id": "info_missing", "last_info_id": None}
    ]
    try:
        SessionRecord.from_dict(broken)
    except ValueError as error:
        assert "unknown message" in str(error)
    else:  # pragma: no cover - defensive
        raise AssertionError("A segment naming an unknown message must be rejected.")

    overlapping = json.loads(json.dumps(payload))
    node = _graph_json(overlapping)["nodes"][topic_id]
    twin = json.loads(json.dumps(node))
    twin["status"] = "folded"
    twin["payload"]["segments"] = [
        {
            "first_info_id": node["payload"]["segments"][0]["first_info_id"],
            "last_info_id": node["payload"]["segments"][0]["first_info_id"],
        }
    ]
    _graph_json(overlapping)["nodes"]["top_twin"] = twin
    try:
        SessionRecord.from_dict(overlapping)
    except ValueError as error:
        assert "overlap" in str(error)
    else:  # pragma: no cover - defensive
        raise AssertionError("Overlapping segments must be rejected.")

    two_active = json.loads(json.dumps(payload))
    clone = json.loads(json.dumps(_graph_json(two_active)["nodes"][topic_id]))
    clone["payload"]["segments"] = []
    _graph_json(two_active)["nodes"]["top_clone"] = clone
    try:
        SessionRecord.from_dict(two_active)
    except ValueError as error:
        assert "more than one active" in str(error)
    else:  # pragma: no cover - defensive
        raise AssertionError("Two active topics must be rejected.")

    # A missing active node is repairable, so it must load.
    repairable = json.loads(json.dumps(payload))
    _graph_json(repairable)["focus_id"] = None
    _graph_json(repairable)["nodes"][topic_id]["status"] = "folded"
    assert SessionRecord.from_dict(repairable).main_context_graph() is not None


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_schema_roundtrip(root)
        _test_membership_is_assigned_on_save(root)
        _test_pivot_return_and_results(root)
        _test_rollback_salvages_membership(root)
        _test_crash_window_repairs(root)
        _test_subdivision(root)
        _test_invalid_records_are_rejected(root)
    print("topic frame schema, membership, transitions, repair, subdivision: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
