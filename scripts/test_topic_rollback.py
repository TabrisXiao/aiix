"""Walk the idea doc's worked example: A → pivot B → return A → user correction."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.runtime.model_gateway import ModelResponse
from aiix.runtime.tool_gateway import DisabledToolGateway


class ScriptedGateway:
    """Serve scripted stage-1/close JSON and scripted assistant replies."""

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
        return ModelResponse(content=json.dumps(payload))

    def complete_context(self, context) -> ModelResponse:
        self.contexts.append(context)
        return ModelResponse(content=self.replies.pop(0) if self.replies else "ok")

    def complete(self, messages, tools, system_prompt=None, model=None, secret_name=None):
        raise AssertionError("unused")


def _turn(app, gateway, session_id, message, signature) -> None:
    session = app.session_service.get_session(session_id)
    engine = app.main_agent_runtime_factory(session)
    engine.run_message(
        session_id=session_id,
        user_message=message,
        runtime_id=session.main_runtime_id,
        turn_signature=signature,
    )
    engine.stop()


def _thread(app, session_id: str, topic_id: str) -> list[str]:
    record = app.session_service.get_session(session_id)
    return [item.content for item in app.topic_service.thread_records(record, topic_id)]


def _visible(gateway) -> list[str]:
    return [message.content for message in gateway.contexts[-1].messages]


def _block(gateway, kind: str) -> str:
    return "\n".join(
        block.content
        for block in gateway.contexts[-1].instructions
        if block.kind == kind
    )


def _worked_example(root: Path) -> None:
    gateway = ScriptedGateway()
    app = build_application(
        data_root=root,
        model_gateway=gateway,
        tool_gateway=DisabledToolGateway(),
    )
    session = app.session_service.create_session(
        title="Data pipeline",
        session_config={"engine": "topic_context_engine"},
    )
    session_id = session.session_id
    app.topic_service.ensure_seeded(
        session_id,
        title="Data pipeline",
        abstract="Designing ingestion for the analytics pipeline.",
    )
    topic_a = str(app.topic_service.get_state(session_id).active_topic_id)

    # --- Topic A opens -------------------------------------------------------
    gateway.replies = ["Batches of 500 records fit the ingest limit."]
    _turn(app, gateway, session_id, "how should the pipeline batch records?", "sig_1")

    # --- A subtask splits off as topic B -------------------------------------
    gateway.internal = [
        {
            "action": "pivot",
            "new_topic": {
                "title": "Schema validation",
                "abstract": "Choosing and wiring a validation approach.",
            },
            "related": [{"topic_id": topic_a, "kind": "subtask_of"}],
            "confidence": 0.84,
        },
        {
            "goal": "Choose a batching strategy for ingestion.",
            "approach": "Sized batches against the documented ingest limit.",
            "results": "Batches of 500 records.",
            "abstract": "Ingestion batching.",
            "completion": "in_progress",
        },
    ]
    gateway.replies = ["Starting a separate topic for schema validation."]
    _turn(
        app,
        gateway,
        session_id,
        "before that, which schema validation library should the pipeline use?",
        "sig_2",
    )
    state = app.topic_service.get_state(session_id)
    topic_b = str(state.active_topic_id)
    assert state.nodes[topic_a].status == "folded"
    assert state.edge(topic_b, topic_a, "subtask_of") is not None
    assert "how should the pipeline batch records?" not in _visible(gateway)

    gateway.replies = ["pydantic reuses the models we already have."]
    _turn(app, gateway, session_id, "compare pydantic against jsonschema", "sig_3")

    # --- Returning to A carries B's results, not B's history ------------------
    gateway.internal = [
        {"action": "return", "target_topic_id": topic_a, "confidence": 0.93},
        {
            "goal": "Pick a schema validation library.",
            "approach": "Compared pydantic and jsonschema against the existing models.",
            "results": "pydantic chosen; jsonschema rejected for duplicating models.",
            "abstract": "Schema validation choice.",
            "completion": "done",
            "exclusion_note": "jsonschema was rejected: it duplicates the models.",
        },
    ]
    gateway.replies = ["Back on ingestion. Batching stays at 500, validated by pydantic."]
    _turn(app, gateway, session_id, "ok, back to the batching work", "sig_4")

    state = app.topic_service.get_state(session_id)
    assert state.active_topic_id == topic_a
    assert state.nodes[topic_b].completion == "done"
    assert state.nodes[topic_b].exclusion_note.startswith("jsonschema was rejected")

    visible = _visible(gateway)
    assert "how should the pipeline batch records?" in visible
    assert "Batches of 500 records fit the ingest limit." in visible
    assert "compare pydantic against jsonschema" not in visible
    results = _block(gateway, "topic_results")
    assert "pydantic chosen" in results
    assert "You just returned" in _block(gateway, "topic_guidance")

    # --- A mis-classified pivot, then the user objects ------------------------
    gateway.internal = [
        {
            "action": "pivot",
            "new_topic": {"title": "Retry policy", "abstract": "Retries on failure."},
            "confidence": 0.71,
        },
        {
            "goal": "Continue ingestion design.",
            "approach": "Settled batching.",
            "results": "Batches of 500.",
            "completion": "in_progress",
        },
    ]
    gateway.replies = ["Treating retries as a separate topic."]
    _turn(
        app,
        gateway,
        session_id,
        "and what should happen when a batch fails partway through?",
        "sig_5",
    )
    state = app.topic_service.get_state(session_id)
    mistaken = str(state.active_topic_id)
    assert mistaken not in {topic_a, topic_b}
    assert mistaken in app.topic_service.rollback_candidates(state)

    gateway.internal = [
        {"action": "rollback", "target_topic_id": mistaken, "salvage": True,
         "confidence": 0.88}
    ]
    gateway.replies = ["You're right — that is the same ingestion work. Continuing."]
    _turn(
        app,
        gateway,
        session_id,
        "no, that is not a separate topic, it is the same ingestion work",
        "sig_6",
    )

    state = app.topic_service.get_state(session_id)
    assert mistaken not in state.nodes
    assert state.active_topic_id == topic_a
    assert not [
        edge for edge in state.edges if mistaken in {edge.source, edge.target}
    ]
    assert state.nodes[topic_a].summary.stale is True

    # Salvage restored reading order: the mistaken topic's messages are back in A,
    # in the order they were originally written.
    thread = _thread(app, session_id, topic_a)
    assert thread.index("how should the pipeline batch records?") < thread.index(
        "and what should happen when a batch fails partway through?"
    )
    assert thread.index(
        "and what should happen when a batch fails partway through?"
    ) < thread.index("no, that is not a separate topic, it is the same ingestion work")
    assert "compare pydantic against jsonschema" not in thread

    record = app.session_service.get_session(session_id)
    assert app.topic_service.uncovered_indices(record) == []
    guidance = _block(gateway, "topic_guidance")
    assert "by mistake" in guidance and "Acknowledge the correction" in guidance

    # Nothing was destroyed: every message still sits in the transcript exactly once.
    info_ids = [
        message.sys.info_id
        for message in app.topic_service.main_messages(record)
    ]
    assert len(info_ids) == len(set(info_ids))
    decisions = [item.action for item in state.decisions]
    assert decisions == [
        # Turn 1 is a policy continue: one topic exists, so there is nothing to
        # return to and the message is too short to plausibly pivot — no inference.
        "continue",
        "pivot",
        "continue",
        "return",
        "pivot",
        "rollback",
    ]


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        _worked_example(Path(temp_dir))
    print("topic worked example: pivot, return with results, correction rollback: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
