"""Exercise job/subagent indexing into the context graph and the folding lens."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.config.session_config import SessionConfigManager
from aiix.domain.context_graph import JobNode, SubagentNode
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolCall,
    InformationMetadata,
)
from aiix.orchestration.session_service import SessionService
from aiix.orchestration.topic_service import TopicService
from aiix.runtime.context_lens import apply_lens
from aiix.runtime.tool_registry import ToolExecutionContext
from aiix.runtime.topic_tools import TopicTools
from aiix.security.secret_store import InMemorySecretStore
from aiix.storage.filesystem import FilesystemStorageProvider


def _service(root: Path) -> SessionService:
    storage = FilesystemStorageProvider(root)
    storage.start()
    return SessionService(
        storage=storage,
        config_manager=SessionConfigManager(InMemorySecretStore()),
        workspace=str(root),
    )


def _call(call_id: str, tool: str, **arguments: object) -> dict[str, object]:
    return {"sys": {"info_id": call_id, "parent_id": None}, "name": tool, "arguments": arguments}


def _assistant(info_id: str, *calls: dict[str, object], content: str = "") -> dict[str, object]:
    return {"info_id": info_id, "role": "agent", "origin": "agent", "content": content, "tool_calls": list(calls)}


def _result(info_id: str, call_id: str, name: str, payload: dict[str, object]) -> dict[str, object]:
    return {
        "info_id": info_id,
        "parent_id": call_id,
        "role": "user",
        "origin": "tool",
        "kind": "tool_result",
        "name": name,
        "content": json.dumps(payload),
    }


def _notice(info_id: str, content: str, origin: str = "tool") -> dict[str, object]:
    return {"info_id": info_id, "role": "user", "origin": origin, "content": content}


def _canonical(records) -> list[CanonicalMessage]:
    """Convert stored records to canonical messages, as the agent loop does."""

    messages: list[CanonicalMessage] = []
    for record in records:
        messages.append(
            CanonicalMessage(
                sys=record.sys,
                role=record.role,
                content=record.content,
                origin=record.origin,
                kind=record.kind,
                name=record.name,
                tool_calls=tuple(
                    CanonicalToolCall(
                        sys=InformationMetadata(info_id=str(call["sys"]["info_id"])),
                        name=str(call["name"]),
                        arguments=dict(call.get("arguments") or {}),
                    )
                    for call in record.tool_calls
                ),
            )
        )
    return messages


def _assert_paired(messages: tuple[CanonicalMessage, ...]) -> None:
    """Every tool result answers a call made by an earlier assistant message."""

    calls: set[str] = set()
    for message in messages:
        for call in message.tool_calls:
            calls.add(call.sys.info_id)
        if message.kind == "tool_result":
            assert str(message.sys.parent_id) in calls, message.sys.info_id
    results = {str(m.sys.parent_id) for m in messages if m.kind == "tool_result"}
    assert calls <= results, calls - results


def _job_session(sessions: SessionService) -> str:
    session = sessions.create_session(title="Jobs")
    sid = session.session_id
    sessions.save_messages(sid, [{"info_id": "m_user", "role": "user", "origin": "user", "content": "run the tests"}])
    sessions.save_messages(
        sid,
        [
            _assistant("m_start", _call("sig_job1", "shell_command", command="pytest -q", mode="job", name="unit tests")),
            _result("r_start", "sig_job1", "shell_command", {"tool_name": "shell_command", "success": True, "output": {"signature": "sig_job1"}}),
        ],
    )
    sessions.save_messages(
        sid,
        [_notice("n_started", 'Shell job started: {"event": "detached_shell_job_started", "signature": "sig_job1", "status": "running"}')],
    )
    # One response mixing a job poll with unrelated work (G4).
    sessions.save_messages(
        sid,
        [
            _assistant(
                "m_poll",
                _call("c_poll", "shell_job_status", signature="sig_job1"),
                _call("c_ls", "shell_command", command="ls"),
                content="Checking on the job.",
            ),
            _result("r_poll", "c_poll", "shell_job_status", {"tool_name": "shell_job_status", "success": True}),
            _result("r_ls", "c_ls", "shell_command", {"tool_name": "shell_command", "success": True, "output": {"stdout": "a.txt"}}),
        ],
    )
    sessions.save_messages(
        sid,
        [
            _assistant("m_wait", _call("c_wait", "shell_job_wait", signature="sig_job1")),
            _result("r_wait", "c_wait", "shell_job_wait", {"tool_name": "shell_job_wait", "success": True}),
        ],
    )
    completion = {
        "event": "detached_shell_job_completed",
        "signature": "sig_job1",
        "status": "succeeded",
        "updated_at": "2026-11-13T00:00:00Z",
        "stdout_tail": "12 passed",
    }
    sessions.save_messages(sid, [_notice("n_done", "Detached shell job completion:\n" + json.dumps(completion))])
    sessions.save_messages(sid, [{"info_id": "m_reply", "role": "agent", "origin": "agent", "content": "All 12 tests pass."}])
    return sid


def _test_job_indexing(root: Path) -> None:
    sessions = _service(root / "jobs")
    sid = _job_session(sessions)
    graph = sessions.get_context_graph(sid)
    job = graph.nodes["sig_job1"]
    assert isinstance(job, JobNode)
    assert job.container_id == "top_root" and job.title == "unit tests"
    assert job.status == "completed" and job.outcome is not None
    assert job.outcome.stdout_tail == "12 passed"
    assert set(graph.claimed_by("sig_job1")) == {"n_started", "c_poll", "c_wait", "n_done"}
    assert "c_ls" not in graph.claims, "unrelated calls in a mixed response stay unclaimed"
    # The stored session reloads and re-validates claims against tool-call ids.
    assert sessions.get_session(sid).main_context_graph().nodes["sig_job1"].status == "completed"


def _test_lens_folds_before_the_boundary(root: Path) -> None:
    sessions = _service(root / "lens")
    sid = _job_session(sessions)
    agent = sessions.get_agent(sid)
    messages = _canonical(agent.messages)

    # Next turn: every exchange is in the past, so the whole job folds.
    folded = apply_lens(agent.context_graph, messages)
    ids = [message.sys.info_id for message in folded.messages]
    for gone in ("n_started", "m_wait", "r_wait", "r_poll", "n_done"):
        assert gone not in ids, gone
    poll_message = next(m for m in folded.messages if m.sys.info_id == "m_poll")
    assert [call.sys.info_id for call in poll_message.tool_calls] == ["c_ls"]
    anchor = next(m for m in folded.messages if m.sys.info_id == "r_start")
    assert "status: completed" in anchor.content and "12 passed" in anchor.content
    assert "via shell_command" in anchor.content
    _assert_paired(folded.messages)
    levels = {node.node_id: node.level for node in folded.view.nodes}
    assert levels["sig_job1"] == "summary" and levels["top_root"] == "expanded"
    assert set(folded.view.folded_ids) == {"n_started", "c_poll", "c_wait", "n_done"}

    # The completion started the current turn: it shows in full, and the anchor
    # still says what was known before the turn began (D7).
    current = apply_lens(agent.context_graph, messages, turn_boundary_info_id="n_done")
    ids = [message.sys.info_id for message in current.messages]
    assert "n_done" in ids and "m_wait" not in ids
    anchor = next(m for m in current.messages if m.sys.info_id == "r_start")
    assert "status: running" in anchor.content and "12 passed" not in anchor.content
    _assert_paired(current.messages)

    # The job started this turn: nothing about it folds yet.
    fresh = apply_lens(agent.context_graph, messages, turn_boundary_info_id="m_start")
    assert len(fresh.messages) == len(messages)
    assert {n.node_id: n.level for n in fresh.view.nodes}["sig_job1"] == "expanded"

    # Without a graph the lens is the identity.
    assert apply_lens(None, messages).messages == tuple(messages)


def _test_subagent_and_handoff(root: Path) -> None:
    sessions = _service(root / "subagent")
    session = sessions.create_session(title="Delegation")
    sid = session.session_id
    child = sessions.create_agent(
        sid,
        agent_area="software_engineering",
        parent_runtime_id=session.main_runtime_id,
        task_name="inspect policy",
        runtime_id="runtime_subagent_x1",
    )
    assert child.context_graph is not None and child.context_graph.focus_id == "top_root"
    sessions.save_messages(
        sid,
        [
            _assistant("m_delegate", _call("c_sub", "start_subagent", area="software_engineering", task_name="inspect policy", task="Find the shell policy.")),
            _result("r_sub", "c_sub", "start_subagent", {"tool_name": "start_subagent", "success": True, "output": {"runtime_id": "runtime_subagent_x1", "subagent_area": "software_engineering", "status": "running"}}),
        ],
    )
    # The child starts a job and hands it to the parent while yielding.
    sessions.save_messages(
        sid,
        [
            _assistant("k_start", _call("sig_child_job", "shell_command", command="make build", mode="job")),
            _result("k_result", "sig_child_job", "shell_command", {"tool_name": "shell_command", "success": True}),
            _assistant("k_yield", _call("c_yield", "yield_control", summary="handing over", handoff_job_signatures=["sig_child_job"])),
            _result("k_yield_result", "c_yield", "yield_control", {"tool_name": "yield_control", "success": True}),
        ],
        runtime_id=child.runtime_id,
    )
    completion = {"runtime_id": "runtime_subagent_x1", "result": "yielded", "content": "Build handed over.", "critical_steps": ["started build"]}
    sessions.save_messages(sid, [_notice("n_sub_done", "Subagent completion:\n" + json.dumps(completion), origin="subagent")])
    # The handed job completes in the parent, which never started it.
    job_done = {"signature": "sig_child_job", "status": "failed", "error": "exit 2", "stderr_tail": "make: *** Error 2"}
    sessions.save_messages(sid, [_notice("n_job_done", "Detached shell job completion:\n" + json.dumps(job_done))])

    record = sessions.get_session(sid)
    parent = record.main_context_graph()
    node = parent.nodes["runtime_subagent_x1"]
    assert isinstance(node, SubagentNode) and node.status == "yielded"
    assert node.outcome is not None and node.outcome.critical_steps == ["started build"]
    assert parent.claims["n_sub_done"] == "runtime_subagent_x1"
    handed = parent.nodes["sig_child_job"]
    assert isinstance(handed, JobNode) and handed.anchor_info_id is None
    assert handed.status == "failed" and handed.outcome.error == "exit 2"
    inner = record.agents[child.runtime_id].context_graph
    assert isinstance(inner.nodes["sig_child_job"], JobNode)
    assert inner.edge("sig_child_job", session.main_runtime_id, "handed_off_to") is not None

    lens = apply_lens(parent, _canonical(record.agents[session.main_runtime_id].messages))
    ids = [message.sys.info_id for message in lens.messages]
    assert "n_sub_done" not in ids, "the completion folds into the delegation anchor"
    assert "n_job_done" in ids, "a claim without an anchor here is never folded (G5)"
    anchor = next(m for m in lens.messages if m.sys.info_id == "r_sub")
    assert "status: yielded" in anchor.content and "Build handed over." in anchor.content
    _assert_paired(lens.messages)


def _test_recovery_marks_lost(root: Path) -> None:
    sessions = _service(root / "lost")
    session = sessions.create_session(title="Lost")
    sid = session.session_id
    sessions.save_messages(
        sid,
        [
            _assistant("m_d", _call("c_d", "start_subagent", task_name="long task", task="t")),
            _result("r_d", "c_d", "start_subagent", {"success": True, "output": {"runtime_id": "runtime_subagent_gone"}}),
        ],
    )
    lost = {"runtime_id": "runtime_subagent_gone", "runtime_kind": "subagent", "result": "lost", "content": "Its outcome is unknown."}
    sessions.save_messages(sid, [_notice("info_lost_runtime_subagent_gone", "Background work lost:" + chr(10) + json.dumps(lost), origin="subagent")])
    node = sessions.get_context_graph(sid).nodes["runtime_subagent_gone"]
    assert node.status == "lost" and "unknown" in node.outcome.result


def _test_tools_on_the_graph(root: Path) -> None:
    sessions = _service(root / "tools")
    sid = _job_session(sessions)
    tools = TopicTools(TopicService(sessions))
    main = sessions.get_session(sid).main_runtime_id
    context = ToolExecutionContext(signature="sig_x", session_id=sid, source_runtime_id=main)
    expanded = tools.expand({"node_id": "sig_job1", "reason": "check"}, context)
    assert expanded.success and expanded.output["outcome"]["stdout_tail"] == "12 passed"
    assert expanded.output["claimed_exchanges"] == 4
    # A normal session's `top_root` never folds: transitions are refused.
    refused = tools.close({"summary": {"goal": "g", "approach": "a", "results": "r"}}, context)
    assert not refused.success and "topic context engine" in str(refused.error)


def _test_bad_records_never_fail_a_save(root: Path) -> None:
    sessions = _service(root / "robust")
    session = sessions.create_session(title="Robust")
    sid = session.session_id
    sessions.save_messages(
        sid,
        [
            _assistant("m_x", _call("c_x", "shell_job_status", signature="sig_unknown")),
            _result("r_x", "c_x", "shell_job_status", {"success": True}),
            _notice("n_x", "Detached shell job completion:\nnot json"),
            _notice("n_y", "Subagent completion:\n{\"runtime_id\": \"runtime_nobody\"}", origin="subagent"),
        ],
    )
    graph = sessions.get_context_graph(sid)
    assert graph.claims == {} and [node.node_id for node in graph.nodes.values()] == ["prompt", "top_root"]


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_job_indexing(root)
        _test_lens_folds_before_the_boundary(root)
        _test_subagent_and_handoff(root)
        _test_recovery_marks_lost(root)
        _test_tools_on_the_graph(root)
        _test_bad_records_never_fail_a_save(root)
    print("context graph job/subagent indexing, folding lens, horizon, handoff: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
