"""Exercise oversize subdivision: triggers, partitions, umbrellas, and replay."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.config.topic_context import TopicContextSettings
from aiix.domain.topics import TopicSummary
from aiix.orchestration.topic_service import TopicService
from aiix.runtime.model_gateway import ModelResponse
from aiix.runtime.tool_gateway import DisabledToolGateway
from aiix.runtime.topic_agent import TopicAgentRuntime
from aiix.runtime.topic_classifier import (
    TopicClassifier,
    TopicSubdivider,
    TopicSummarizer,
)
from aiix.runtime.topic_context import TopicContextComposer


class ScriptedGateway:
    """Serve scripted JSON to the internal stages and text to the main loop."""

    def __init__(self) -> None:
        self.internal: list[object] = []
        self.replies: list[str] = []
        self.contexts: list[object] = []

    def start(self) -> None:
        return None

    def check_status(self):
        from aiix.unit import UnitStatus, UnitStatusCode

        return UnitStatus(UnitStatusCode.GOOD)

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        payload = self.internal.pop(0) if self.internal else {"action": "continue"}
        if payload == "boom":
            raise RuntimeError("unavailable")
        if callable(payload):
            payload = payload(messages[-1].content if messages else "")
        return ModelResponse(content=json.dumps(payload))

    def complete_context(self, context) -> ModelResponse:
        self.contexts.append(context)
        return ModelResponse(content=self.replies.pop(0) if self.replies else "ok")

    def complete(self, messages, tools, system_prompt=None, model=None, secret_name=None):
        raise AssertionError("unused")


SETTINGS = TopicContextSettings.from_dict(
    {"subdivide_threshold_chars": 300, "subdivide_max_children": 4}
)


def _application(root: Path, gateway: ScriptedGateway):
    return build_application(
        data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway()
    )


def _engine(app, gateway: ScriptedGateway, session) -> TopicAgentRuntime:
    """Build a topic engine with a low subdivision threshold."""

    topics = TopicService(app.session_service, SETTINGS)
    return TopicAgentRuntime(
        session_service=app.session_service,
        model_gateway=gateway,
        tool_registry=app.agent_tool_registries[0],
        tool_gateway=DisabledToolGateway(),
        memory_service=app.memory_service,
        topic_service=topics,
        classifier=TopicClassifier(gateway, SETTINGS),
        summarizer=TopicSummarizer(gateway, SETTINGS),
        subdivider=TopicSubdivider(gateway, SETTINGS),
        composer=TopicContextComposer(topics, SETTINGS),
        settings=SETTINGS,
    )


def _grow(app, session_id: str, count: int, size: int = 120) -> list[str]:
    """Append `count` bulky user messages to the main transcript."""

    session = app.session_service.get_session(session_id)
    ids = []
    for index in range(count):
        record = app.session_service.save_message(
            session_id=session_id,
            runtime_id=session.main_runtime_id,
            role="user",
            origin="user",
            content=f"message {index} " + "x" * size,
        )
        ids.append(record.sys.info_id)
    return ids


def _topic_session(app, title: str = "Long topic"):
    session = app.session_service.create_session(
        title=title, session_config={"engine": "topic_context_engine"}
    )
    TopicService(app.session_service, SETTINGS).ensure_seeded(
        session.session_id, title=title, abstract="One long stretch of work."
    )
    return session


def _partition(info_ids: list[str], head: str, resume: str = "c2") -> dict[str, object]:
    midpoint = len(info_ids) // 2
    return {
        "children": [
            {
                "child_id": "c1",
                "title": "Earlier work",
                "abstract": "The first half.",
                "first_info_id": head,
                "last_info_id": info_ids[midpoint - 1],
            },
            {
                "child_id": "c2",
                "title": "Later work",
                "abstract": "The second half.",
                "first_info_id": info_ids[midpoint],
                "last_info_id": info_ids[-1],
            },
        ],
        "resume_child_id": resume,
        "parent_abstract": "The umbrella topic covering both halves.",
    }


def _test_turn_start_trigger(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "turnstart", gateway)
    session = _topic_session(app)
    session_id = session.session_id
    topics = TopicService(app.session_service, SETTINGS)
    parent = str(topics.get_state(session_id).active_topic_id)
    info_ids = _grow(app, session_id, 6)
    head = app.session_service.get_session(session_id).agents[
        session.main_runtime_id
    ].messages[0].sys.info_id

    gateway.internal = [_partition(info_ids, head)]
    gateway.replies = ["Split the earlier work into subtopics; continuing here."]
    engine = _engine(app, gateway, session)
    engine.run_message(
        session_id=session_id,
        user_message="what is the next step here?",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_1",
    )
    engine.stop()

    state = topics.get_state(session_id)
    assert state.nodes[parent].status == "folded"
    assert state.nodes[parent].segments == []
    assert state.nodes[parent].abstract.startswith("The umbrella topic")
    children = [
        node for node in state.nodes.values() if node.origin == "subdivide"
    ]
    assert len(children) == 2
    active = str(state.active_topic_id)
    assert active in {node.topic_id for node in children}
    for child in children:
        edge = state.edge(child.topic_id, parent, "subtask_of")
        assert edge is not None and edge.structural

    record = app.session_service.get_session(session_id)
    assert topics.uncovered_indices(record) == []
    # The new message joined the continuing child, not the folded parent.
    assert "what is the next step here?" in [
        item.content for item in topics.thread_records(record, active)
    ]
    decision = next(
        item for item in state.decisions if item.action == "subdivide"
    )
    assert decision.partition["parent"] == parent
    assert len(decision.partition["children"]) == 2

    # The children sit well below the threshold, so the trigger does not refire.
    gateway.internal = []
    gateway.replies = ["carrying on"]
    engine = _engine(app, gateway, session)
    engine.run_message(
        session_id=session_id,
        user_message="and after that?",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_2",
    )
    engine.stop()
    assert (
        len([item for item in topics.get_state(session_id).decisions
             if item.action == "subdivide"])
        == 1
    )


def _test_return_trigger_lands_on_the_resume_child(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "returntrigger", gateway)
    session = _topic_session(app, "Oversized target")
    session_id = session.session_id
    topics = TopicService(app.session_service, SETTINGS)
    target = str(topics.get_state(session_id).active_topic_id)
    info_ids = _grow(app, session_id, 6)
    head = app.session_service.get_session(session_id).agents[
        session.main_runtime_id
    ].messages[0].sys.info_id

    topics.apply_pivot(
        session_id,
        title="Side quest",
        abstract="A short detour.",
        summary=TopicSummary(goal="G", approach="A", results="R"),
    )
    _grow(app, session_id, 1, size=10)
    assert topics.is_oversized(app.session_service.get_session(session_id), target)

    gateway.internal = [
        {"action": "return", "target_topic_id": target, "confidence": 0.95},
        {
            "goal": "Finish the detour.",
            "approach": "Handled it.",
            "results": "Done.",
            "completion": "done",
        },
        _partition(info_ids, head, resume="c1"),
    ]
    gateway.replies = ["Back on the main work, now split into subtopics."]
    engine = _engine(app, gateway, session)
    engine.run_message(
        session_id=session_id,
        user_message="alright, let's get back to the main line of work now",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_1",
    )
    engine.stop()

    state = topics.get_state(session_id)
    assert target not in [state.active_topic_id]
    assert state.nodes[target].status == "folded"
    active = state.nodes[str(state.active_topic_id)]
    assert active.origin == "subdivide"
    assert active.title == "Earlier work"
    subdivide = next(item for item in state.decisions if item.action == "subdivide")
    assert subdivide.partition["resume_child_id"] == active.topic_id


def _test_bad_partition_leaves_the_topic_alone(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "badpartition", gateway)
    session = _topic_session(app)
    session_id = session.session_id
    topics = TopicService(app.session_service, SETTINGS)
    parent = str(topics.get_state(session_id).active_topic_id)
    info_ids = _grow(app, session_id, 6)

    # A partition that skips the head does not cover the parent's span.
    gateway.internal = [
        {
            "children": [
                {
                    "child_id": "c1",
                    "title": "A",
                    "abstract": "",
                    "first_info_id": info_ids[0],
                    "last_info_id": info_ids[2],
                },
                {
                    "child_id": "c2",
                    "title": "B",
                    "abstract": "",
                    "first_info_id": info_ids[3],
                    "last_info_id": info_ids[-1],
                },
            ],
            "resume_child_id": "c2",
            "parent_abstract": "Umbrella.",
        }
    ]
    gateway.replies = ["carrying on"]
    engine = _engine(app, gateway, session)
    engine.run_message(
        session_id=session_id,
        user_message="keep going please",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_1",
    )
    engine.stop()

    state = topics.get_state(session_id)
    assert state.active_topic_id == parent
    assert state.nodes[parent].status == "active"
    assert not [item for item in state.decisions if item.action == "subdivide"]

    # An unavailable subdivider is the same degraded-but-working outcome.
    gateway.internal = ["boom"]
    gateway.replies = ["still going"]
    engine = _engine(app, gateway, session)
    engine.run_message(
        session_id=session_id,
        user_message="and again",
        runtime_id=session.main_runtime_id,
        turn_signature="sig_2",
    )
    engine.stop()
    assert topics.get_state(session_id).active_topic_id == parent


def _test_recursive_subdivision_and_replay(root: Path) -> None:
    gateway = ScriptedGateway()
    app = _application(root / "recursive", gateway)
    session = _topic_session(app)
    session_id = session.session_id
    topics = TopicService(app.session_service, SETTINGS)
    parent = str(topics.get_state(session_id).active_topic_id)
    info_ids = _grow(app, session_id, 8)
    head = app.session_service.get_session(session_id).agents[
        session.main_runtime_id
    ].messages[0].sys.info_id

    first = topics.apply_subdivision(
        session_id,
        parent_id=parent,
        children=_children(_partition(info_ids, head)["children"]),
        resume_label="c2",
        parent_abstract="Umbrella.",
        turn_signature="sig_1",
    )
    child = first.resume_child_id
    record = app.session_service.get_session(session_id)
    assert topics.is_oversized(record, child)

    covered = topics.thread_records(record, child)
    grandchildren = [
        {
            "child_id": "g1",
            "title": "Later, first part",
            "abstract": "",
            "first_info_id": covered[0].sys.info_id,
            "last_info_id": covered[1].sys.info_id,
        },
        {
            "child_id": "g2",
            "title": "Later, second part",
            "abstract": "",
            "first_info_id": covered[2].sys.info_id,
            "last_info_id": covered[-1].sys.info_id,
        },
    ]
    second = topics.apply_subdivision(
        session_id,
        parent_id=child,
        children=_children(grandchildren),
        resume_label="g2",
        turn_signature="sig_2",
    )
    state = topics.get_state(session_id)
    # A child that outgrows the threshold hangs its own children under *it*.
    for grandchild in second.child_ids:
        assert state.edge(grandchild, child, "subtask_of") is not None
        assert state.edge(grandchild, parent, "subtask_of") is None
    assert state.nodes[child].status == "folded"
    assert topics.uncovered_indices(app.session_service.get_session(session_id)) == []

    # A recorded partition replays verbatim: same child ids, same boundaries, and
    # no classifier or subdivider inference (§11.6).
    recorded = next(
        item.partition
        for item in topics.get_state(session_id).decisions
        if item.action == "subdivide" and item.partition["parent"] == parent
    )
    replay_gateway = ScriptedGateway()
    replayed_app = _application(root / "replayed", replay_gateway)
    replayed = replayed_app.session_service.create_session(
        title="Replayed", session_config={"engine": "topic_context_engine"}
    )
    replay_topics = TopicService(replayed_app.session_service, SETTINGS)
    source = app.session_service.get_session(session_id)
    for message in topics.main_messages(source):
        replayed_app.session_service.save_message(
            session_id=replayed.session_id,
            runtime_id=replayed.main_runtime_id,
            info_id=message.sys.info_id,
            role=message.role,
            origin=message.origin,
            content=message.content,
        )
    # Rebuild the parent exactly as the recording left it: one open segment over the
    # copied transcript, under the recorded parent id.
    head = recorded["children"][0]["first_info_id"]

    def seed(state, record) -> None:
        from aiix.domain.topics import TopicNode, TopicSegment
        from aiix.domain.protocol import utc_now_iso

        state.nodes[parent] = TopicNode(
            topic_id=parent,
            title="Long topic",
            abstract="",
            status="active",
            created_at=utc_now_iso(),
            updated_at=utc_now_iso(),
            segments=[TopicSegment(first_info_id=head)],
        )
        state.active_topic_id = parent

    replayed_app.session_service.mutate_topic_state(replayed.session_id, seed)

    result = replay_topics.replay_subdivision(replayed.session_id, recorded)
    replay_state = replay_topics.get_state(replayed.session_id)
    assert set(result.child_ids) == {
        child["topic_id"] for child in recorded["children"]
    }
    assert replay_state.decisions[-1].source == "replay"
    assert replay_state.decisions[-1].partition["children"] == recorded["children"]
    assert replay_gateway.contexts == []
    replay_record = replayed_app.session_service.get_session(replayed.session_id)
    for child in recorded["children"]:
        covered = replay_topics.thread_records(replay_record, child["topic_id"])
        assert covered[0].sys.info_id == child["first_info_id"]


def _children(raw: list[dict[str, object]]):
    from aiix.orchestration.topic_service import SubdivisionChild

    return [
        SubdivisionChild(
            label=str(item["child_id"]),
            title=str(item["title"]),
            abstract=str(item.get("abstract", "")),
            first_info_id=str(item["first_info_id"]),
            last_info_id=str(item["last_info_id"]),
        )
        for item in raw
    ]


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_turn_start_trigger(root)
        _test_return_trigger_lands_on_the_resume_child(root)
        _test_bad_partition_leaves_the_topic_alone(root)
        _test_recursive_subdivision_and_replay(root)
    print("topic subdivision triggers, partitions, recursion, and replay: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
