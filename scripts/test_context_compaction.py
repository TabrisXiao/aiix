"""Exercise the context size limit and automatic context compaction (G11)."""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.config.context_settings import ContextLimitSettings
from aiix.domain.context_graph import (
    COMPACTION_NODE_ID,
    CompactionNode,
    ContextGraph,
    compaction_node_id,
)
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.domain.topics import TopicSummary
from aiix.inference_context import build_session_context_snapshots
from aiix.runtime.context_compaction import (
    SUMMARY_PART_KIND,
    TOOL_SUMMARY_MAX_CHARS,
    TOOL_SUMMARY_PREFIX,
    CONVERSATION_STAGES,
    TOPIC_STAGES,
    TopicGraphSkimStage,
    ConversationHistoryStage,
    ContextCompactor,
    ContextLimitExceeded,
    apply_compaction,
    estimate_snapshot_tokens,
)
from aiix.runtime.model_gateway import ModelResponse
from aiix.runtime.tool_gateway import DisabledToolGateway

TOOL_PROMPT_MARK = "Condense old tool results"
SUMMARY_PROMPT_MARK = "Summarize the earlier part"


class RecordingGateway:
    """Answer main-loop inferences and summarizer calls, keeping what it was given."""

    def __init__(self, *, fail_summaries: bool = False) -> None:
        self.contexts: list[ContextSnapshot] = []
        self.summary_calls: list[str] = []
        self.tool_calls: list[str] = []
        self.fail_summaries = fail_summaries

    def start(self) -> None:
        return None

    def complete_context(self, context: ContextSnapshot) -> ModelResponse:
        self.contexts.append(context)
        return ModelResponse(content="done")

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        _ = (session_config, tools)
        prompt = messages[-1].content
        if TOOL_PROMPT_MARK in (system_prompt or ""):
            self.tool_calls.append(prompt)
            if self.fail_summaries:
                raise RuntimeError("summarizer down")
            entries = json.loads(prompt)
            return ModelResponse(
                content=json.dumps(
                    {
                        "summaries": [
                            {"id": entry["id"], "summary": "listed files: " + "x" * 900}
                            for entry in entries
                        ]
                    }
                )
            )
        if SUMMARY_PROMPT_MARK in (system_prompt or ""):
            self.summary_calls.append(prompt)
            if self.fail_summaries:
                raise RuntimeError("summarizer down")
            return ModelResponse(content="GOAL: finish the compaction test.")
        # Anything else is a topic-engine stage (triage, router): always CONTINUE.
        return ModelResponse(content=json.dumps({"action": "continue"}))

    def complete(self, *args, **kwargs):
        raise AssertionError("unused")


def _app(root: Path, gateway: RecordingGateway):
    return build_application(
        data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway()
    )


def _run(app, session, engine, text: str, signature: str):
    return engine.run_message(
        session_id=session.session_id,
        user_message=text,
        runtime_id=session.main_runtime_id,
        turn_signature=signature,
    )


def _baseline_tokens(root: Path) -> int:
    """Return the estimated size of a one-message context: the fixed overhead."""

    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Baseline")
    engine = app.main_agent_runtime_factory(session)
    _run(app, session, engine, "next", "sig_base")
    engine.stop()
    app.stop()
    return estimate_snapshot_tokens(gateway.contexts[0])


def _seed(app, session, *, turns: int, user_chars: int, tool_chars: int) -> None:
    """Write past turns straight into the transcript."""

    for turn in range(turns):
        messages: list[dict[str, object]] = [
            {"role": "user", "origin": "user", "content": f"turn {turn} " + "u" * user_chars}
        ]
        if tool_chars:
            call_id = f"call_{turn}"
            messages.append(
                {
                    "role": "agent",
                    "origin": "agent",
                    "content": "",
                    "tool_calls": [
                        {
                            "sys": {"info_id": call_id, "parent_id": None},
                            "name": "shell_command",
                            "arguments": {"command": f"ls dir{turn}"},
                        }
                    ],
                }
            )
            messages.append(
                {
                    "role": "user",
                    "origin": "tool",
                    "kind": "tool_result",
                    "name": "shell_command",
                    "parent_id": call_id,
                    "content": json.dumps({"stdout": "f" * tool_chars}),
                }
            )
        messages.append({"role": "agent", "origin": "agent", "content": f"answer {turn}"})
        app.session_service.save_messages(
            session.session_id, messages, runtime_id=session.main_runtime_id
        )


def _engine(app, session, *, limit: int, target: int):
    engine = app.main_agent_runtime_factory(session)
    engine._context_compactor = ContextCompactor(
        ContextLimitSettings(limit_tokens=limit, compaction_target_ratio=target / limit)
    )
    return engine


def _compaction(app, session) -> CompactionNode | None:
    graph = app.session_service.get_context_graph(session.session_id)
    return graph.compaction() if graph is not None else None


def _assert_paired(snapshot: ContextSnapshot) -> None:
    seen_calls: set[str] = set()
    for message in snapshot.messages:
        seen_calls.update(call.sys.info_id for call in message.tool_calls)
        if message.kind == "tool_result":
            assert message.sys.parent_id in seen_calls, "a tool result lost its call"


def _test_settings() -> None:
    default = ContextLimitSettings.from_dict(None)
    assert default.limit_for(None) is None, "no window and no explicit limit: no limit"
    assert default.limit_for(1000) == 900
    assert default.target_for(1000) == 600
    explicit = ContextLimitSettings.from_dict(
        {"limit_tokens": 50, "limit_ratio": 0.5, "compaction_target_ratio": 0.5}
    )
    assert explicit.limit_for(None) == 50 and explicit.limit_for(10_000) == 50
    assert explicit.target_for(50) == 25
    fallback = ContextLimitSettings.from_dict(
        {"limit_tokens": -3, "limit_ratio": 7, "compaction_target_ratio": 0}
    )
    assert fallback == ContextLimitSettings()


def _test_node_round_trip() -> None:
    graph = ContextGraph.seeded(at="2026-01-01T00:00:00Z", root_topic=True)
    graph.nodes[COMPACTION_NODE_ID] = CompactionNode(
        node_id=COMPACTION_NODE_ID,
        title="Context compaction",
        abstract="",
        status="active",
        created_at="t",
        updated_at="t",
        container_id=graph.root_id,
        through_info_id="info_1",
        summary="GOAL: x",
        tool_summaries={"info_2": "short"},
        compactions=2,
    )
    loaded = ContextGraph.from_dict(graph.to_dict())
    node = loaded.compaction()
    assert node is not None and node.summary == "GOAL: x" and node.compactions == 2
    assert node.tool_summaries == {"info_2": "short"}
    assert apply_compaction(None, []) == []


def _test_under_limit_untouched(root: Path, base: int) -> None:
    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Under")
    _seed(app, session, turns=2, user_chars=40, tool_chars=200)
    engine = _engine(app, session, limit=base + 10_000, target=base + 5_000)
    _run(app, session, engine, "next", "sig_under")
    assert not gateway.tool_calls and not gateway.summary_calls
    assert _compaction(app, session) is None, "a fitting context is never compacted"
    engine.stop()
    app.stop()


def _test_tool_results_step(root: Path, base: int) -> None:
    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Tools")
    _seed(app, session, turns=6, user_chars=40, tool_chars=6000)
    limit, target = base + 6000, base + 2500
    engine = _engine(app, session, limit=limit, target=target)
    _run(app, session, engine, "next", "sig_tools")

    node = _compaction(app, session)
    assert node is not None and node.compactions == 1
    assert node.through_info_id is None and not node.summary, "step 1 sufficed"
    assert len(node.tool_summaries) == 6 and gateway.tool_calls and not gateway.summary_calls
    for summary in node.tool_summaries.values():
        assert summary.startswith(TOOL_SUMMARY_PREFIX)
        assert len(summary) <= TOOL_SUMMARY_MAX_CHARS, "a tool summary stays within 600"
    sent = gateway.contexts[-1]
    assert estimate_snapshot_tokens(sent) <= target
    results = [m for m in sent.messages if m.kind == "tool_result"]
    assert len(results) == 6 and all(m.content.startswith(TOOL_SUMMARY_PREFIX) for m in results)
    _assert_paired(sent)
    stored = app.session_service.get_agent(session.session_id, session.main_runtime_id)
    assert any(len(m.content) > 6000 for m in stored.messages), "the transcript is untouched"
    engine.stop()
    app.stop()


def _test_summary_step(root: Path, base: int, *, fail: bool) -> None:
    gateway = RecordingGateway(fail_summaries=fail)
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Summary")
    _seed(app, session, turns=6, user_chars=4000, tool_chars=0)
    limit, target = base + 4000, base + 2500
    engine = _engine(app, session, limit=limit, target=target)
    _run(app, session, engine, "next", "sig_summary")

    node = _compaction(app, session)
    assert node is not None and node.through_info_id is not None and node.summary
    assert gateway.summary_calls, "the session's model was asked for the summary"
    if fail:
        assert "digest" in node.summary, "a failed summarizer falls back to a digest"
    else:
        assert node.summary == "GOAL: finish the compaction test."
        assert "Word limit" in gateway.summary_calls[0]
    sent = gateway.contexts[-1]
    assert estimate_snapshot_tokens(sent) <= limit
    assert sent.messages[-1].content == "next", "the current turn is kept"
    parts = [part for part in sent.graph if part.kind == SUMMARY_PART_KIND]
    assert len(parts) == 1 and node.summary in parts[0].content
    assert not any(m.content.startswith("turn 0 ") for m in sent.messages), "oldest turn summarized"
    _assert_paired(sent)

    if not fail:
        # The next turn fits: no new compaction, and the summary is byte-identical.
        calls = len(gateway.summary_calls)
        _run(app, session, engine, "again", "sig_again")
        assert len(gateway.summary_calls) == calls
        again = gateway.contexts[-1]
        assert again.project().system_prompt == sent.project().system_prompt
        assert _compaction(app, session).compactions == 1
    engine.stop()
    app.stop()


def _test_cannot_fit(root: Path, base: int) -> None:
    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Tiny")
    engine = _engine(app, session, limit=max(base // 2, 1), target=max(base // 4, 1))
    try:
        result = _run(app, session, engine, "next", "sig_tiny")
    except ContextLimitExceeded:
        pass
    else:
        assert getattr(result, "status", "") == "failed", "an unfittable context fails the turn"
    assert not gateway.contexts, "an over-limit context never reaches the provider"
    engine.stop()
    app.stop()


def _test_calibration() -> None:
    compactor = ContextCompactor()
    key = ("s", "r")
    assert compactor.calibration(key) == 1.0

    class Fixed:
        def project(self):
            from aiix.domain.context_snapshot import ProjectedRequest

            return ProjectedRequest(system_prompt="x" * 400, messages=(), tools=())

    compactor.observe(Fixed(), key, 200)
    assert compactor.calibration(key) == 2.0
    compactor.observe(Fixed(), key, 100_000)
    assert compactor.calibration(key) == 4.0, "calibration is clamped"


def _topic_turn(app, session, text: str, signature: str, *, limit: int, target: int):
    engine = _engine(app, session, limit=limit, target=target)
    try:
        return _run(app, session, engine, text, signature)
    finally:
        engine.stop()


def _test_pipelines() -> None:
    assert isinstance(CONVERSATION_STAGES[0], ConversationHistoryStage)
    assert isinstance(TOPIC_STAGES[0], ConversationHistoryStage), "topics run the same stage first"
    assert isinstance(TOPIC_STAGES[1], TopicGraphSkimStage), "then the graph skim"
    assert compaction_node_id() == COMPACTION_NODE_ID
    assert compaction_node_id("topic_a") == "compaction.topic_a"


def _assert_dump_matches_compaction(root: Path, session, live: ContextSnapshot) -> None:
    snapshots = build_session_context_snapshots(root, session.session_id)
    dumped = next(s for s in snapshots if s.origin.runtime_id == session.main_runtime_id)
    assert dumped.messages == live.messages
    summaries = [p for p in live.graph if p.kind == SUMMARY_PART_KIND]
    assert summaries and [p for p in dumped.graph if p.kind == SUMMARY_PART_KIND] == summaries


def _test_topic_engine(root: Path, base: int) -> None:
    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(
        title="Topic", session_config={"engine": "topic_context_engine"}
    )
    roomy = base + 100_000
    for turn in range(6):
        _topic_turn(
            app, session, f"turn {turn} " + "u" * 4000, f"sig_t{turn}", limit=roomy, target=roomy
        )
    assert not gateway.summary_calls, "nothing is compacted under the limit"
    before = gateway.contexts[-1]
    topic_id = before.focus.node_id
    assert topic_id != "top_root", "the inference ran in a topic frame"

    # The same conversation compaction runs over the ACTIVE topic's thread.
    size = estimate_snapshot_tokens(before)
    _topic_turn(app, session, "next", "sig_next", limit=size, target=size - 4000)
    graph = app.session_service.get_context_graph(session.session_id)
    node = graph.compaction(topic_id)
    assert node is not None and node.container_id == topic_id, "the topic owns its compaction"
    assert graph.compaction() is None, "no linear-scope node in a topic session"
    compacted = [item.node_id for item in graph.nodes.values() if isinstance(item, CompactionNode)]
    assert compacted == [compaction_node_id(topic_id)], "only the expanded topic is compacted"
    assert node.through_info_id is not None and gateway.summary_calls
    sent = gateway.contexts[-1]
    assert sent.focus.node_id == topic_id and sent.messages[-1].content == "next"
    assert [part.kind for part in sent.graph][:1] == [SUMMARY_PART_KIND]
    assert estimate_snapshot_tokens(sent) <= size
    _assert_paired(sent)

    # Even after skimming, the fixed prompt and tool definitions must fit.
    calls = len(gateway.contexts)
    try:
        result = _topic_turn(app, session, "tiny", "sig_tiny", limit=base // 2, target=base // 4)
    except ContextLimitExceeded:
        pass
    else:
        assert getattr(result, "status", "") == "failed", "an unfittable context fails the turn"
    assert len(gateway.contexts) == calls, "an over-limit context never reaches the provider"

    # A manual compaction summarizes the expanded topic's thread up to its latest
    # safe cut, under the limit, into the same topic's node.
    engine = _engine(app, session, limit=roomy, target=roomy)
    through = graph.compaction(topic_id).through_info_id
    result = engine.compact_now(
        session_id=session.session_id,
        runtime_id=session.main_runtime_id,
        signature="sig_manual_topic",
    )
    engine.stop()
    assert result is not None and "summary" in result.steps
    _assert_dump_matches_compaction(root, session, result.snapshot)
    graph = app.session_service.get_context_graph(session.session_id)
    manual = graph.compaction(topic_id)
    assert manual.through_info_id != through and manual.compactions == node.compactions + 1
    assert [n.node_id for n in graph.nodes.values() if isinstance(n, CompactionNode)] == [
        compaction_node_id(topic_id)
    ]
    app.stop()


def _test_graph_only(root: Path, *, manual: bool) -> None:
    gateway = RecordingGateway()
    engine_settings = {"topic_context_engine": {"index_max_entries": 9, "abstract_max_chars": 200}}
    root.mkdir()
    (root / "config.json").write_text(json.dumps({"core": {"engine": engine_settings}}), encoding="utf-8")
    app = build_application(
        data_root=root, model_gateway=gateway, tool_gateway=DisabledToolGateway(),
        engine_defaults=engine_settings,
    )
    session = app.session_service.create_session(
        title="Short thread", session_config={"engine": "topic_context_engine"}
    )
    sid = session.session_id
    topic = app.topic_service.ensure_seeded(sid, title="First topic")
    for i in range(12):
        app.topic_service.apply_pivot(
            sid, title=f"Topic {i}", abstract="indexed details " * 15,
            related=[{"topic_id": topic, "kind": "relates_to"}],
            summary=TopicSummary(results="finished work " * 150),
            turn_signature=f"pivot_{i}",
        )
        topic = app.topic_service.get_state(sid).focus_id
    original, = build_session_context_snapshots(root, sid)
    fixed = estimate_snapshot_tokens(replace(original, graph=()))
    limit, target = fixed + 420, fixed + 300
    assert estimate_snapshot_tokens(original) > limit
    engine = _engine(app, session, limit=limit, target=target)
    try:
        if manual:
            result = engine.compact_now(session_id=sid, runtime_id=session.main_runtime_id, signature="manual")
            assert result and result.steps == ["topic_graph_skim"]
            snapshot = result.snapshot
        else:
            _run(app, session, engine, "short question", "auto")
            snapshot = gateway.contexts[-1]
        assert estimate_snapshot_tokens(snapshot) <= target
        assert not gateway.summary_calls and not gateway.tool_calls
        graph = app.session_service.get_context_graph(sid)
        node = graph.compaction(topic)
        assert node.graph_part_limits and not node.through_info_id
        assert len(graph.topics()) == 13
        dumped, = build_session_context_snapshots(root, sid)
        index = next(p for p in snapshot.graph if p.kind == "topic_index")
        assert index.content.endswith("…") and index in dumped.graph
        assert len(index.content) < len(next(p.content for p in original.graph if p.kind == "topic_index"))
        # A changed index is fresh evidence. A previous cut must not mask it.
        def rename(graph, stored_session):
            entries, _ = app.topic_service.index_entries(stored_session)
            graph.topic(entries[-1].node_id).title = "Newly renamed topic"

        app.session_service.mutate_context_graph(sid, rename)
        refreshed, = build_session_context_snapshots(root, sid)
        assert "Newly renamed topic" in next(p.content for p in refreshed.graph if p.kind == "topic_index")
    finally:
        engine.stop()
        app.stop()


def _test_manual_compaction(root: Path) -> None:
    gateway = RecordingGateway()
    app = _app(root, gateway)
    session = app.session_service.create_session(title="Manual")
    engine = _engine(app, session, limit=1_000_000, target=600_000)
    manual = dict(session_id=session.session_id, runtime_id=session.main_runtime_id)
    assert engine.compact_now(signature="sig_empty", **manual) is None, "nothing to compact"
    assert _compaction(app, session) is None, "an empty compaction is not stored"

    _seed(app, session, turns=4, user_chars=100, tool_chars=300)
    result = engine.compact_now(signature="sig_manual", **manual)
    assert result is not None and result.steps == ["summary"], "far under the limit, still"
    _assert_dump_matches_compaction(root, session, result.snapshot)
    node = _compaction(app, session)
    stored = app.session_service.get_agent(session.session_id, session.main_runtime_id).messages
    last_user = max(
        index for index, m in enumerate(stored) if m.role == "user" and m.kind != "tool_result"
    )
    assert node.through_info_id == stored[last_user - 1].sys.info_id, "the latest safe cut"
    assert node.compactions == 1 and gateway.summary_calls and not gateway.tool_calls

    _run(app, session, engine, "next", "sig_after")
    sent = gateway.contexts[-1]
    assert [part.kind for part in sent.graph if part.kind == SUMMARY_PART_KIND]
    assert sent.messages[0].content.startswith("turn 3 "), "the last exchange is kept"
    _assert_paired(sent)
    assert _compaction(app, session).compactions == 1, "the next turn does not compact again"
    engine.stop()
    app.stop()


def _test_compact_command(root: Path) -> None:
    """`/compact` runs through the interface, the orchestrator, and the agent runtime."""

    import io
    import os
    import sys
    import threading
    import time

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from aiix.orchestration.ports import InterfaceEndpoint
    from aiix.runtime.usage_cost_plugin import UsageSnapshot
    from aiix_cli.renderer import CliRenderer
    from aiix_interface import InterfaceConfig
    from inproc_harness import InProcApp

    os.environ["AIIX_HOME"] = str(root)
    entered = threading.Event()
    resume = threading.Event()

    class PausedGateway(RecordingGateway):
        def complete_for_session(self, session_config, messages, tools, system_prompt=None):
            response = super().complete_for_session(session_config, messages, tools, system_prompt)
            if SUMMARY_PROMPT_MARK in (system_prompt or ""):
                entered.set()
                assert resume.wait(10), "summarizer never released"
                response.usage = UsageSnapshot("mock", "mock", 500, 50, 20, 520, 0.01, "mock")
            return response

    gateway = PausedGateway()
    root.mkdir()
    settings = {"limit_tokens": 77777, "compaction_target_ratio": 0.75}
    (root / "config.json").write_text(json.dumps({"core": {"context": settings}}), encoding="utf-8")
    harness = InProcApp(InterfaceConfig.load(), model_gateway=gateway)
    session_id = harness.start()
    responses = InterfaceEndpoint.PortDataType.RUN_RESPONSE

    def settle() -> None:
        deadline = time.time() + 10
        while harness.client.has_active_work() and time.time() < deadline:
            time.sleep(0.02)
        assert not harness.client.has_active_work(), "the request closed"
        # The reply reaches the frontend just before the runtime retires the
        # operation; a request sent in between is queued (a message) or busy.
        runtime = harness.orchestrator._session_runtime(session_id, "agent")  # noqa: SLF001
        while runtime.check_status().active_operations and time.time() < deadline:
            time.sleep(0.02)

    try:
        runtime = harness.orchestrator._session_runtime(session_id, "agent")
        assert runtime.module.engine._context_compactor.settings == ContextLimitSettings.from_dict(settings)
        for turn in range(3):
            harness.protocol.handle_input(f"question {turn}")
            settle()
        reply = harness.protocol.handle_input("/compact now")
        assert reply.status["code"] == "INVALID_ARGUMENT"
        previous = harness.context.session_service.get_session(session_id).session_metadata["conversation_status"]

        def check_usage(signature: str, calls: int) -> None:
            updated = next(e.payload.session_metadata["conversation_status"] for e in harness.events
                           if e.signature == signature and e.data_type is InterfaceEndpoint.PortDataType.SESSION_UPDATED)
            for key, delta in (
                ("total_model_calls", 1), ("total_tokens", 520), ("total_input_tokens", 500),
                ("total_output_tokens", 20), ("total_cached_input_tokens", 50), ("total_estimated_cost_usd", 0.01),
            ):
                assert updated[key] == previous[key] + calls * delta, (key, updated)
            for key in ("last_round_tokens", "last_round_estimated_cost_usd", "last_turn_status", "context_tokens"):
                assert updated[key] == previous[key], key

        # Stop during the first summary, leaving its candidate node unpublished.
        first = harness.protocol.handle_input("/compact").data["signature"]
        assert entered.wait(5)
        harness.client.interrupt_run()
        assert harness.wait_for(lambda e: getattr(e.payload, "summary", "") == "Run interrupt requested.")
        resume.set()
        assert harness.wait_for(lambda e: e.signature == first and e.final and e.payload.mode == "interrupted")
        settle()
        assert harness.context.session_service.get_context_graph(session_id).compaction() is None
        check_usage(first, 1)

        entered.clear()
        resume.clear()
        reply = harness.protocol.handle_input("/compact")
        assert reply.status["code"] == "COMPACTING", reply.to_dict()
        signature = reply.data["signature"]
        assert entered.wait(5)
        followup = harness.client.send_message("question queued during compaction")
        assert harness.wait_for(lambda e: e.signature == followup and getattr(e.payload, "status", "") == "queued")
        resume.set()
        assert harness.wait_for(
            lambda e: e.data_type is responses
            and e.signature == signature
            and getattr(e.payload, "mode", "") == "compacted"
        ), harness.types()
        check_usage(signature, 2)
        assert harness.wait_for(lambda e: e.signature == followup and e.final and e.payload.status == "applied")
        assert harness.wait_for(
            lambda e: e.data_type is responses and str(e.signature).startswith("sig_wake") and e.final
        )
        assert any(m.content == "question queued during compaction" for m in gateway.contexts[-1].messages)
        settle()
        graph = harness.context.session_service.get_context_graph(session_id)
        assert graph.compaction() is not None and gateway.summary_calls
        log = io.StringIO()
        renderer = CliRenderer(log_mode="raw", output_stream=log)
        for event in harness.events:
            if event.data_type is responses:
                renderer.render_item(event)
        assert signature in log.getvalue() and "[orchestrator]" in log.getvalue()
    finally:
        resume.set()
        harness.stop()


def main() -> int:
    _test_settings()
    _test_node_round_trip()
    _test_calibration()
    _test_pipelines()
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        base = _baseline_tokens(root / "base")
        _test_under_limit_untouched(root / "under", base)
        _test_tool_results_step(root / "tools", base)
        _test_summary_step(root / "summary", base, fail=False)
        _test_summary_step(root / "digest", base, fail=True)
        _test_cannot_fit(root / "tiny", base)
        _test_topic_engine(root / "topic", base)
        _test_graph_only(root / "graph-auto", manual=False)
        _test_graph_only(root / "graph-manual", manual=True)
        _test_manual_compaction(root / "manual")
        _test_compact_command(root / "command")
    print("context size limit and compaction: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
