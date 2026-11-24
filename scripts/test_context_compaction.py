"""Exercise the context size limit and automatic context compaction (G11)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.config.context_settings import ContextLimitSettings
from aiix.domain.context_graph import (
    COMPACTION_NODE_ID,
    CompactionNode,
    ContextGraph,
)
from aiix.domain.context_snapshot import ContextSnapshot
from aiix.runtime.context_compaction import (
    SUMMARY_PART_KIND,
    TOOL_SUMMARY_MAX_CHARS,
    TOOL_SUMMARY_PREFIX,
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
        raise AssertionError("unexpected internal inference")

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


def main() -> int:
    _test_settings()
    _test_node_round_trip()
    _test_calibration()
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        base = _baseline_tokens(root / "base")
        _test_under_limit_untouched(root / "under", base)
        _test_tool_results_step(root / "tools", base)
        _test_summary_step(root / "summary", base, fail=False)
        _test_summary_step(root / "digest", base, fail=True)
        _test_cannot_fit(root / "tiny", base)
    print("context size limit and compaction: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
