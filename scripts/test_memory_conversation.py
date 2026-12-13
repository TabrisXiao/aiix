"""Verify conversation memory: recording at fold/session end, recall_context, and its approval."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiix.bootstrap import build_application  # noqa: E402
from modules.memory.records import BehaviorMemory, ConversationMemory  # noqa: E402
from aiix.domain.topics import TopicSummary  # noqa: E402
from aiix.orchestration.event_contract import SessionCreate  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint, OrchestratorEndpoint  # noqa: E402
from modules.memory.conversation import (  # noqa: E402
    CONTEXT_REMOVED,
    RECALL_CONTEXT_TOOL,
    RECORDED_THROUGH_KEY,
    parse_ref,
)
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402
from aiix.runtime.tool_policy import AllowAllToolCallPolicy  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402

_CLOSE_MARKER = "Summarize one finished stretch of conversation"
_REGISTER_MARKER = "Decide whether each new memory item repeats a stored one"


def _close_summary(abstract: str = "Planned the memory design.") -> str:
    return json.dumps(
        {
            "goal": "Design memory for aiix",
            "approach": "Discussed classes",
            "results": "Five classes agreed",
            "abstract": abstract,
            "completion": "done",
            "exclusion_note": None,
            "candidate_memories": [],
        }
    )


class _SummaryGateway(MockModelGateway):
    """Answer topic-close calls with a scripted summary; everything else is mock."""

    def __init__(self) -> None:
        super().__init__()
        self.summaries: list[str] = []
        self.close_calls = 0
        self.filings: list[object] = []

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        if system_prompt and _CLOSE_MARKER in system_prompt:
            self.close_calls += 1
            if self.summaries:
                return ModelResponse(content=self.summaries.pop(0))
            return ModelResponse(content="not json")
        if system_prompt and _REGISTER_MARKER in system_prompt:
            reply = self.filings.pop(0) if self.filings else {"action": "skip"}
            return ModelResponse(content=json.dumps(reply))
        return super().complete_for_session(session_config, messages, tools, system_prompt)


def _app(root: Path, gateway=None):
    return build_application(
        data_root=root,
        model_gateway=gateway or _SummaryGateway(),
        tool_gateway=DisabledToolGateway(),
    )


def _say(app, session, role: str, content: str, origin: str | None = None) -> str:
    record = app.session_service.save_message(
        session_id=session.session_id,
        runtime_id=session.main_runtime_id,
        role=role,
        origin=origin or ("user" if role == "user" else "agent"),
        content=content,
    )
    return record.sys.info_id


def _ctx(session_id: str) -> ToolExecutionContext:
    return ToolExecutionContext(
        signature="sig_recall", session_id=session_id, source_runtime_id="runtime_main"
    )


def _run_turns(app, session_id: str, texts: tuple[str, ...]) -> None:
    """Send each message only once the previous turn has fully finished.

    A message sent while the agent is still busy is queued as a mid-turn
    instruction rather than starting a run of its own, which is not what these
    checks exercise.
    """

    for text in texts:
        app.protocol.handle_input(text)
        assert app.wait_for(
            lambda event: event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            and event.session_id == session_id,
            timeout=10,
        ), f"no reply to {text!r}"
        deadline = time.time() + 10
        while app.orchestrator.has_active_run(session_id) and time.time() < deadline:
            time.sleep(0.02)
        assert not app.orchestrator.has_active_run(session_id)
        with app._lock:  # noqa: SLF001
            app.events.clear()


def _test_ref_parsing() -> None:
    assert parse_ref("sess_a#topic_1") == ("sess_a", "topic_1", None)
    assert parse_ref("sess_a@m1..m9") == ("sess_a", None, ("m1", "m9"))
    for bad in ("", "sess_a", "#t", "sess_a@m1", "sess_a@..m2", "sess_a#"):
        assert parse_ref(bad) is None, bad
    print("conversation ref parsing: ok")


def _test_topic_fold_records_conversation(root: Path) -> None:
    app = _app(root)
    try:
        session = app.session_service.create_session(
            title="Topics", session_config={"engine": "topic_context_engine"}
        )
        sid = session.session_id
        topics = app.topic_service
        topics.ensure_seeded(sid, title="Memory design", abstract="Designing memory classes.")
        first = str(topics.get_state(sid).focus_id)
        _say(app, session, "user", "Let us design the memory classes.")

        # Without the write lease nothing is recorded.
        topics.apply_pivot(sid, title="Other", abstract="Something else.")
        assert app.module_manager._loaded["memory"].instance.store.list_items("conversation") == []

        assert app.module_manager._loaded["memory"].instance.store.claim(sid)
        second = str(topics.get_state(sid).focus_id)
        _say(app, session, "user", "Now the gateway models.")
        topics.apply_return(sid, target_topic_id=first)
        assert app.module_manager._loaded["memory"].instance.store.list_items("conversation") == [
            ConversationMemory(title="Other", abstract="Something else.", ref=f"{sid}#{second}")
        ]
        # An empty topic folding records nothing.
        topics.apply_pivot(sid, title="Empty", abstract="Never used.")
        empty = str(topics.get_state(sid).focus_id)
        topics.apply_return(sid, target_topic_id=first)
        assert all(item.ref != f"{sid}#{empty}" for item in app.module_manager._loaded["memory"].instance.store.list_items("conversation"))

        # Session end records the active topic from its own abstract.
        app.module_manager._loaded["memory"].instance.conversations.record_session(app.session_service.get_session(sid))
        refs = [item.ref for item in app.module_manager._loaded["memory"].instance.store.list_items("conversation")]
        assert refs[0] == f"{sid}#{first}"
    finally:
        app.stop()
    print("topic fold and session end record conversation memory: ok")


def _test_normal_session_end_summarizes(root: Path) -> None:
    gateway = _SummaryGateway()
    app = _app(root, gateway)
    try:
        session = app.session_service.create_session(title="New Session")
        sid = session.session_id
        assert app.module_manager._loaded["memory"].instance.store.claim(sid)
        recorder = app.module_manager._loaded["memory"].instance.conversations

        first = _say(app, session, "user", "Hi there.")
        recorder.record_session(app.session_service.get_session(sid))
        assert gateway.close_calls == 0, "one user message is too thin to summarize"

        _say(app, session, "agent", "Hello.")
        last = _say(app, session, "user", "Design the memory classes with me.")
        gateway.summaries.append(_close_summary())
        recorder.record_session(app.session_service.get_session(sid))
        assert app.module_manager._loaded["memory"].instance.store.list_items("conversation") == [
            ConversationMemory(
                title="Design memory for aiix",
                abstract="Planned the memory design.",
                ref=f"{sid}@{first}..{last}",
            )
        ]
        assert app.session_service.get_session_metadata(sid)[RECORDED_THROUGH_KEY] == last

        # Nothing new since the last record: no summarizer call.
        calls = gateway.close_calls
        recorder.record_session(app.session_service.get_session(sid))
        assert gateway.close_calls == calls

        # The next stretch starts after the recorded one, under process authority
        # even after another session took the lease in this process.
        later_first = _say(app, session, "user", "Next, the recall tool.")
        later_last = _say(app, session, "user", "And its approval rule.")
        other = app.session_service.create_session(title="Other")
        assert app.module_manager._loaded["memory"].instance.store.claim(other.session_id)
        gateway.summaries.append(_close_summary("Designed recall_context."))
        recorder.record_session(app.session_service.get_session(sid))
        refs = [item.ref for item in app.module_manager._loaded["memory"].instance.store.list_items("conversation")]
        assert refs[0] == f"{sid}@{later_first}..{later_last}"

        # A failed summary records nothing and leaves the marker in place.
        _say(app, session, "user", "One more thing.")
        _say(app, session, "user", "And another.")
        recorder.record_session(app.session_service.get_session(sid))
        assert len(app.module_manager._loaded["memory"].instance.store.list_items("conversation")) == 2
        assert app.session_service.get_session_metadata(sid)[RECORDED_THROUGH_KEY] == later_last

        # The snapshot for another session shows the abstracts with their refs.
        block = app.module_manager._loaded["memory"].instance.store.conversation_block("sess_fresh")
        assert f"(ref: {sid}@{first}..{last})" in block
    finally:
        app.stop()
    print("normal session end summarizes new stretches: ok")


def _test_recall_context(root: Path) -> None:
    app = _app(root)
    try:
        old = app.session_service.create_session(title="Old")
        first = _say(app, old, "user", "Let us pick a database.")
        _say(app, old, "agent", "Postgres fits.")
        last = _say(app, old, "user", "Agreed, Postgres.")
        current = app.session_service.create_session(title="Current")
        cid = current.session_id
        assert app.module_manager._loaded["memory"].instance.store.claim(cid)
        range_ref = f"{old.session_id}@{first}..{last}"
        app.module_manager._loaded["memory"].instance.store.register(
            cid, ConversationMemory(title="DB", abstract="Chose Postgres.", ref=range_ref)
        )
        app.module_manager._loaded["memory"].instance.store.register(
            cid, ConversationMemory(title="Newer", abstract="Later topic.", ref="sess_x#t1")
        )
        recorder = app.module_manager._loaded["memory"].instance.conversations

        policy = app.module_manager.memory_access
        for ref in (range_ref, "sess_gone#topic_1"):
            policy.evaluate(RECALL_CONTEXT_TOOL, {"ref": ref}, None, session_id=cid).on_approved()
        result = app.module_manager.memory_hooks.tools.call(RECALL_CONTEXT_TOOL, {"ref": range_ref}, _ctx(cid))
        assert result.success, result.error
        transcript = result.output["transcript"]
        assert transcript.splitlines() == [
            "[user] Let us pick a database.",
            "[agent] Postgres fits.",
            "[user] Agreed, Postgres.",
        ]
        assert result.output["omitted_messages"] == 0
        # A recall moves the item to the top.
        assert app.module_manager._loaded["memory"].instance.store.list_items("conversation")[0].ref == range_ref

        for ref, expected in (
            ("sess_gone#topic_1", CONTEXT_REMOVED),
            (f"{old.session_id}@{first}..missing", CONTEXT_REMOVED),
            (f"{old.session_id}#no_topic", CONTEXT_REMOVED),
            (f"{cid}#topic", "already in context"),
            ("nonsense", "not a conversation ref"),
        ):
            failed = app.module_manager.memory_hooks.tools.call(RECALL_CONTEXT_TOOL, {"ref": ref}, _ctx(cid))
            assert not failed.success and expected in (failed.error or ""), (ref, failed)

        # A long transcript keeps its opening and its end.
        for index in range(60):
            _say(app, old, "user", f"note {index} " + "x" * 900)
        long_last = app.topic_service.main_messages(
            app.session_service.get_session(old.session_id)
        )[-1].sys.info_id
        long_ref = f"{old.session_id}@{first}..{long_last}"
        result = app.module_manager.memory_hooks.tools.call(RECALL_CONTEXT_TOOL, {"ref": long_ref}, _ctx(cid))
        lines = result.output["transcript"].splitlines()
        assert lines[0] == "[user] Let us pick a database."
        assert lines[-1].startswith("[user] note 59")
        assert result.output["omitted_messages"] > 0
        assert any("messages omitted" in line for line in lines)
    finally:
        app.stop()
    print("recall_context: range, errors, truncation, touch: ok")


def _test_recall_approval_once_per_session(root: Path) -> None:
    app = _app(root)
    try:
        old = app.session_service.create_session(title="Old")
        first = _say(app, old, "user", "First.")
        last = _say(app, old, "user", "Second.")
        current = app.session_service.create_session(title="Current")
        cid = current.session_id
        policy = app.module_manager.memory_access
        ref = f"{old.session_id}@{first}..{last}"

        decision = policy.evaluate(RECALL_CONTEXT_TOOL, {"ref": ref}, None, session_id=cid)
        assert decision.requires_confirmation
        assert decision.confirmation_options == ["approve", "reject"]
        denied = app.module_manager.memory_hooks.tools.call(RECALL_CONTEXT_TOOL, {"ref": ref}, _ctx(cid))
        assert not denied.success
        decision.on_approved()
        assert app.module_manager.memory_hooks.tools.call(RECALL_CONTEXT_TOOL, {"ref": ref}, _ctx(cid)).success
        again = policy.evaluate(
            RECALL_CONTEXT_TOOL, {"ref": f"{old.session_id}@{last}..{last}"}, None, session_id=cid
        )
        assert not again.requires_confirmation
        # A different earlier session, or a different current session, asks again.
        assert policy.evaluate(
            RECALL_CONTEXT_TOOL, {"ref": "sess_other#t"}, None, session_id=cid
        ).requires_confirmation
        assert policy.evaluate(
            RECALL_CONTEXT_TOOL, {"ref": ref}, None, session_id="sess_new"
        ).requires_confirmation
        # Other tools defer to the wrapped policy.
        assert not policy.evaluate("aiix_guide", {}, None).requires_confirmation
    finally:
        app.stop()
    print("recall approval once per recalled session: ok")


def _test_orchestrated_session_end(root: Path) -> None:
    gateway = _SummaryGateway()
    config = InterfaceConfig.default(workspace=root / "orchestrated")
    app = InProcApp(config, model_gateway=gateway)
    first_session = app.start()
    try:
        context = app.context
        names = {d.name for d in context.main_tool_registry.list_definitions()}
        assert RECALL_CONTEXT_TOOL in names
        assert RECALL_CONTEXT_TOOL not in {
            d.name for d in context.subagent_tool_registry.list_definitions()
        }
        _run_turns(app, first_session, ("Plan the memory design.", "Add the recall tool."))

        # Switching sessions ends the first one: its stretch is summarized.
        gateway.summaries.append(_close_summary("Session one."))
        # The harness drainer owns the inbox, so ask without blocking on it.
        app.client._send(  # noqa: SLF001
            app.client._build_package(  # noqa: SLF001
                OrchestratorEndpoint.PortDataType.SESSION_CREATE,
                SessionCreate(title="Second", workspace=str(root)),
            )
        )
        assert app.wait_for(
            lambda event: event.data_type is InterfaceEndpoint.PortDataType.SESSION_STATUS
            and event.session_id not in (None, first_session),
            timeout=10,
        )
        with app._lock:  # noqa: SLF001
            second_session = next(
                event.session_id
                for event in app.events
                if event.data_type is InterfaceEndpoint.PortDataType.SESSION_STATUS
                and event.session_id != first_session
            )
            app.events.clear()
        app.client._session_id = second_session  # noqa: SLF001
        assert context.module_manager._loaded["memory"].instance.tools.wait_idle()
        refs = [item.ref for item in context.module_manager._loaded["memory"].instance.store.list_items("conversation")]
        assert len(refs) == 1 and refs[0].startswith(f"{first_session}@")
        assert context.module_manager._loaded["memory"].instance.store.can_write(second_session)

        _run_turns(app, second_session, ("Second session work.", "More second session work."))
        gateway.summaries.append(_close_summary("Session two."))
    finally:
        # Shutdown ends the current session too.
        app.orchestrator.stop()
        app.stop()
    stored = json.loads((root / "orchestrated" / "memory.json").read_text(encoding="utf-8"))
    abstracts = [item["abstract"] for item in stored["conversation"]]
    assert abstracts == ["Session two.", "Session one."], abstracts
    assert not (root / "orchestrated" / "memory.json.lock").exists()
    print("orchestrated session switch and shutdown record conversations: ok")


class _RecallGateway(MockModelGateway):
    """Main agent recalls the same earlier session twice, then answers."""

    def __init__(self, ref: str) -> None:
        super().__init__()
        self.ref = ref

    def complete_context(self, context) -> ModelResponse:  # noqa: ANN001
        results = [m for m in context.messages if m.kind == "tool_result"]
        if len(results) < 2:
            return ModelResponse(
                content="Recalling the earlier conversation.",
                tool_calls=[
                    RequestedToolCall(
                        id=f"sig_recall_{len(results)}",
                        name=RECALL_CONTEXT_TOOL,
                        arguments={"ref": self.ref},
                    )
                ],
            )
        outputs = [json.loads(result.content) for result in results]
        found = sum(1 for output in outputs if output.get("success"))
        return ModelResponse(content=f"Recalled {found} time(s).")


def _test_recall_confirmation_end_to_end(root: Path) -> None:
    config = InterfaceConfig.default(workspace=root / "recall-e2e")
    gateway = _RecallGateway("pending")
    app = InProcApp(config, model_gateway=gateway)
    app.start()
    try:
        context = app.context
        old = context.session_service.create_session(title="Old")
        first = _say(context, old, "user", "Pick a database.")
        last = _say(context, old, "user", "Postgres it is.")
        gateway.ref = f"{old.session_id}@{first}..{last}"

        app.protocol.handle_input("What did we decide about the database?")
        assert app.wait_for(
            lambda event: event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED,
            timeout=10,
        )
        with app._lock:  # noqa: SLF001
            first_request = next(
                event
                for event in app.events
                if event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
            )
        assert first_request.payload.requires_confirmation is True
        app.client.confirm_tool(first_request.payload.signature, "approve")
        assert app.wait_for(
            lambda event: event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE,
            timeout=10,
        ), "recall run did not finish"
        with app._lock:  # noqa: SLF001
            requests = [
                event.payload
                for event in app.events
                if event.data_type is InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED
            ]
            response = next(
                event.payload
                for event in app.events
                if event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            )
        # Only the first recall into that session asked the user.
        assert [request.requires_confirmation for request in requests] == [True, False]
        assert response.content == "Recalled 2 time(s)."
    finally:
        app.stop()
    print("recall_context approval end to end: ok")


def _test_fold_promotes_candidates(root: Path) -> None:
    gateway = _SummaryGateway()
    app = _app(root, gateway)
    try:
        session = app.session_service.create_session(
            title="Candidates", session_config={"engine": "topic_context_engine"}
        )
        sid = session.session_id
        topics = app.topic_service
        topics.ensure_seeded(sid, title="Preferences", abstract="Working preferences.")
        folding = str(topics.get_state(sid).focus_id)
        _say(app, session, "user", "I prefer short answers; we deploy on Fridays.")
        store = app.module_manager._loaded["memory"].instance.store
        assert store.claim(sid)
        store.register(sid, BehaviorMemory(text="Prefer short answers always."))
        # Only the preference has a close stored match, so one check runs; it
        # answers "same", which refreshes the stored item instead of adding.
        gateway.filings.append({"verdicts": [{"verdict": "same", "target": 1}]})
        topics.apply_pivot(
            sid,
            title="Next",
            abstract="Other work.",
            summary=TopicSummary(goal="G", approach="A", results="R"),
            fold_fields={"candidate_memories": [
                {"content": "Prefers short answers.", "kind": "preference"},
                {"content": "Deploys happen on Fridays.", "kind": "fact"},
            ]},
        )
        assert app.module_manager._loaded["memory"].instance.tools.wait_idle()
        assert [item.text for item in store.list_items("behavior")] == ["Prefer short answers always."]
        assert [item.text for item in store.list_items("key_info")] == ["Deploys happen on Fridays."]
        assert not gateway.filings
        owned = topics.get_state(sid).nodes[folding].attachments.modules["memory"]
        fold = next(v for k, v in owned.items() if k.startswith("fold:"))
        statuses = {item["content"]: item["status"] for item in fold["candidate_memories"]}
        assert statuses == {
            "Prefers short answers.": "promoted",
            "Deploys happen on Fridays.": "promoted",
        }
    finally:
        app.stop()
    print("fold files memory candidates through the worker: ok")


def main() -> int:
    _test_ref_parsing()
    with tempfile.TemporaryDirectory(prefix="aiix-memory-conversation-") as raw_root:
        root = Path(raw_root)
        _test_topic_fold_records_conversation(root / "topics")
        _test_fold_promotes_candidates(root / "candidates")
        _test_normal_session_end_summarizes(root / "normal")
        _test_recall_context(root / "recall")
        _test_recall_approval_once_per_session(root / "approval")
        _test_orchestrated_session_end(root)
        _test_recall_confirmation_end_to_end(root)
    print("memory conversation test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
