"""Verify memory_register / memory_search, the memory worker, and memory runtime routing."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from modules.memory.settings import MemorySettings  # noqa: E402
from modules.memory.records import (  # noqa: E402
    ExperienceMemory,
    KeyInfoMemory,
    TermMemory,
)
from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from modules.memory.store import HISTORICAL_NOTE, MemoryStore  # noqa: E402
from modules.memory.tools import (  # noqa: E402
    MEMORY_TOOL_GROUP,
    MemoryToolService,
    MemoryWorker,
    looks_like_secret,
)
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from modules.memory.repository import FilesystemMemoryRepository, MemoryLayout  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402

_REGISTER_MARKER = "File one note into the agent's long-term memory"
_SEARCH_MARKER = "Find the memory items that answer one query"


class _ScriptedWorkerGateway:
    """Answer worker calls from a queue of JSON replies, recording each prompt."""

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        _ = (session_config, tools, system_prompt)
        self.prompts.append(messages[0].content)
        reply = self.replies.pop(0) if self.replies else "not json"
        if isinstance(reply, Exception):
            raise reply
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return ModelResponse(content=content)


def _tools(
    root: Path,
    replies: list[object],
    *,
    settings: dict | None = None,
    session_config: dict | None = None,
) -> tuple[MemoryToolService, MemoryStore, _ScriptedWorkerGateway]:
    memory = MemoryStore(
        FilesystemMemoryRepository(MemoryLayout(root)),
        settings=MemorySettings.from_dict(settings),
    )
    gateway = _ScriptedWorkerGateway(replies)
    config = {"model": "mock", "enable_memory": True, **(session_config or {})}
    tools = MemoryToolService(memory, MemoryWorker(gateway), lambda _s, _r: config)
    return tools, memory, gateway


def _ctx(session_id: str = "sess_a") -> ToolExecutionContext:
    return ToolExecutionContext(
        signature="sig_memory", session_id=session_id, source_runtime_id="runtime_main"
    )


def _register(tools: MemoryToolService, memory_class: str, note: str, session_id="sess_a"):
    return tools.memory_register(
        {"memory_class": memory_class, "note": note}, _ctx(session_id)
    )


def _test_register_files_in_background(root: Path) -> None:
    tools, memory, gateway = _tools(
        root,
        [
            {
                "action": "add",
                "item": {
                    "situation": "Running grep in PowerShell",
                    "lesson": "grep is not installed; use Select-String or rg.",
                },
                "replaces": None,
            },
            {"action": "add", "item": {"text": "Deploy to staging first."}},
            {
                "action": "update",
                "item": {"text": "Deploy to canary first, then staging."},
                "replaces": 1,
            },
            {"action": "skip", "item": {}, "replaces": None},
        ],
    )
    try:
        assert memory.claim("sess_a")
        result = _register(tools, "experience", "grep failed: not recognized in pwsh")
        assert result.success and result.output["status"] == "queued"
        assert tools.wait_idle()
        assert memory.list_items("experience") == [
            ExperienceMemory(
                situation="Running grep in PowerShell",
                lesson="grep is not installed; use Select-String or rg.",
            )
        ]
        # The worker sees the class, the numbered queue, and the note.
        assert "Class: experience" in gateway.prompts[0]
        assert "grep failed" in gateway.prompts[0]

        _register(tools, "key_info", "staging before prod")
        assert tools.wait_idle()
        _register(tools, "key_info", "now canary before staging")
        assert tools.wait_idle()
        assert '1. {"text": "Deploy to staging first."}' in gateway.prompts[2]
        # An update replaces the superseded item instead of keeping both.
        assert memory.list_items("key_info") == [
            KeyInfoMemory(text="Deploy to canary first, then staging.")
        ]

        _register(tools, "behavior", "user said thanks")
        assert tools.wait_idle()
        assert memory.list_items("behavior") == []
    finally:
        tools.stop()
        memory.stop()
    print("register: queued, filed, updated, skipped: ok")


def _test_register_refusals(root: Path) -> None:
    tools, memory, gateway = _tools(root, [], settings={"terms": {"enabled": False}})
    try:
        assert memory.claim("sess_a")
        cases = [
            (("conversation", "x"), "Unsupported memory class"),
            (("terms", "ACE means agentic context engineering"), "turned off"),
            (("key_info", "   "), "empty"),
            (("key_info", "my api_key = sk-abcdefghijklmnopqrstuv"), "secret"),
            (("key_info", "x" * 2001), "longer than"),
        ]
        for (memory_class, note), expected in cases:
            result = _register(tools, memory_class, note)
            assert not result.success and expected in (result.error or ""), result
        # A session without the write lease is read-only.
        result = _register(tools, "key_info", "Uses port 8443 locally.", session_id="sess_b")
        assert not result.success and "read-only" in (result.error or "")
        assert gateway.prompts == []
    finally:
        tools.stop()
        memory.stop()

    off_tools, off_memory, _ = _tools(
        root / "off", [], session_config={"enable_memory": False}
    )
    try:
        result = _register(off_tools, "key_info", "Uses port 8443 locally.")
        assert not result.success and "turned off for this session" in (result.error or "")
    finally:
        off_tools.stop()
        off_memory.stop()

    assert looks_like_secret("token: ghp_abcdefghijklmnopqrstuvwx")
    assert not looks_like_secret("Use the token bucket algorithm for rate limits.")
    print("register refusals: class, switch, empty, secret, length, lease: ok")


def _test_worker_failure_fallbacks(root: Path) -> None:
    tools, memory, _ = _tools(
        root,
        [
            RuntimeError("model down"),
            RuntimeError("model down"),
            {"action": "add", "item": {"text": "Password: hunter2-secret-value"}},
        ],
    )
    try:
        assert memory.claim("sess_a")
        # Text-shaped classes are filed as written when the model is unavailable.
        _register(tools, "key_info", "Prefers metric units in reports.")
        # Experience needs a situation and a lesson, so it is not guessed.
        _register(tools, "experience", "Something about builds failed.")
        # A worker that echoes a secret is still refused at write time.
        _register(tools, "key_info", "the login detail the user mentioned")
        assert tools.wait_idle()
        assert memory.list_items("key_info") == [
            KeyInfoMemory(text="Prefers metric units in reports.")
        ]
        assert memory.list_items("experience") == []
    finally:
        tools.stop()
        memory.stop()
    print("worker failure fallbacks and secret guard: ok")


def _test_search(root: Path) -> None:
    tools, memory, gateway = _tools(
        root,
        [{"matches": [2]}, "not json", {"matches": []}],
    )
    try:
        assert memory.claim("sess_a")
        memory.register("sess_a", TermMemory(term="ACE", means="Agentic Context Engineering"))
        memory.register("sess_a", TermMemory(term="TUI", means="the Textual frontend"))
        for text in ("Uses port 8443 locally.", "Deploy to staging first."):
            memory.register("sess_a", KeyInfoMemory(text=text))

        # An exact term hit needs no model call and moves the term to the top.
        result = tools.memory_search({"memory_class": "terms", "query": "ace"}, _ctx())
        assert result.output["matches"] == [
            {"term": "ACE", "means": "Agentic Context Engineering"}
        ]
        assert result.output["note"] == HISTORICAL_NOTE
        assert gateway.prompts == []
        assert memory.list_items("terms")[0].term == "ACE"

        # Ranked local keyword match.
        result = tools.memory_search(
            {"memory_class": "key_info", "query": "which port for local dev?"}, _ctx()
        )
        assert result.output["matches"] == [{"text": "Uses port 8443 locally."}]
        assert memory.list_items("key_info")[0].text == "Uses port 8443 locally."

        # A second local match also avoids the gateway.
        result = tools.memory_search(
            {"memory_class": "key_info", "query": "staging deploy order"}, _ctx()
        )
        assert result.output["matches"] == [{"text": "Deploy to staging first."}]

        # No match points the agent at the user.
        result = tools.memory_search(
            {"memory_class": "key_info", "query": "favorite color"}, _ctx()
        )
        assert result.output["matches"] == []
        assert "ask the user" in result.output["note"]

        # An empty class answers without a model call.
        assert gateway.prompts == []
        calls = len(gateway.prompts)
        result = tools.memory_search(
            {"memory_class": "experience", "query": "build"}, _ctx()
        )
        assert result.success and result.output["matches"] == []
        assert len(gateway.prompts) == calls

        # A read-only session can search but does not reorder the queue.
        before = [item.key() for item in memory.list_items("terms")]
        result = tools.memory_search(
            {"memory_class": "terms", "query": "TUI"}, _ctx("sess_reader")
        )
        assert result.output["matches"][0]["term"] == "TUI"
        assert [item.key() for item in memory.list_items("terms")] == before

        result = tools.memory_search({"memory_class": "behavior", "query": "x"}, _ctx())
        assert not result.success
    finally:
        tools.stop()
        memory.stop()
    print("search: exact, ranked local, empty, read-only: ok")


class _MemoryFlowGateway(MockModelGateway):
    """Main agent registers a term, then searches it; the worker files the note."""

    def complete_context(self, context) -> ModelResponse:  # noqa: ANN001
        results = [m for m in context.messages if m.kind == "tool_result"]
        if not results:
            return ModelResponse(
                content="Remembering the acronym.",
                tool_calls=[
                    RequestedToolCall(
                        id="sig_memory_register",
                        name="memory_register",
                        arguments={
                            "memory_class": "terms",
                            "note": "User says ACE means Agentic Context Engineering",
                        },
                    )
                ],
            )
        if results[-1].name == "memory_register":
            return ModelResponse(
                content="Checking memory.",
                tool_calls=[
                    RequestedToolCall(
                        id="sig_memory_search",
                        name="memory_search",
                        arguments={"memory_class": "terms", "query": "ACE"},
                    )
                ],
            )
        found = json.loads(results[-1].content)["output"]["matches"]
        return ModelResponse(content=f"Memory found {len(found)} term(s).")

    def complete_for_session(self, session_config, messages, tools, system_prompt=None):
        if system_prompt and _REGISTER_MARKER in system_prompt:
            return ModelResponse(
                content=json.dumps(
                    {
                        "action": "add",
                        "item": {"term": "ACE", "means": "Agentic Context Engineering"},
                        "replaces": None,
                    }
                )
            )
        return super().complete_for_session(session_config, messages, tools, system_prompt)


def _test_runtime_routing(root: Path) -> None:
    config = InterfaceConfig.default(workspace=root / "orchestrated")
    app = InProcApp(config, model_gateway=_MemoryFlowGateway())
    session_id = app.start()
    try:
        context = app.context
        # The main agent is shown the memory tools; subagents never are.
        main_names = {d.name for d in context.main_tool_registry.list_definitions()}
        sub_names = {d.name for d in context.subagent_tool_registry.list_definitions()}
        assert {"memory_register", "memory_search"} <= main_names
        assert not {"memory_register", "memory_search"} & sub_names
        session = context.session_service.get_session(session_id)
        assert context.module_manager._loaded["memory"].instance.store.can_write(session_id)
        memory_runtimes = [
            state
            for state in context.runtime_registry.list_states()
            if state.runtime_kind == "module.memory.memory" and state.status != "lost"
        ]
        assert len(memory_runtimes) == 1 and memory_runtimes[0].session_id is None

        app.protocol.handle_input("ACE means Agentic Context Engineering, remember it")
        assert app.wait_for(
            lambda event: event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE,
            timeout=15,
        ), "memory flow did not finish"
        assert context.module_manager._loaded["memory"].instance.tools.wait_idle()
        assert context.module_manager._loaded["memory"].instance.store.list_items("terms") == [
            TermMemory(term="ACE", means="Agentic Context Engineering")
        ]
        session = context.session_service.get_session(session_id)
        main = session.agents[session.main_runtime_id]
        results = {m.name: m.content for m in main.messages if m.kind == "tool_result"}
        assert json.loads(results["memory_register"])["output"]["status"] == "queued"
        assert app.wait_for(
            lambda event: getattr(event.payload, "content", "")
            in {"Memory found 0 term(s).", "Memory found 1 term(s)."},
            timeout=5,
        )
        memory_file = json.loads(
            (root / "orchestrated" / "memory.json").read_text(encoding="utf-8")
        )
        assert memory_file == {
            "terms": [{"term": "ACE", "means": "Agentic Context Engineering"}]
        }
    finally:
        app.stop()
    print("memory runtime routing end to end: ok")


def _test_memory_off_hides_tools(root: Path) -> None:
    config = InterfaceConfig.default(workspace=root / "hidden")
    app = InProcApp(config, model_gateway=MockModelGateway())
    app.start()
    try:
        engine = app.context.main_agent_runtime_factory(
            app.context.session_service.get_session(app.client.session_id)
        )
        shown = {d.tool_group for d in engine.list_tool_definitions("general")}
        hidden = {
            d.tool_group
            for d in engine.list_tool_definitions("general", memory_enabled=False)
        }
        assert MEMORY_TOOL_GROUP in shown and MEMORY_TOOL_GROUP not in hidden
        engine.stop()
    finally:
        app.stop()
    print("memory tools hidden when memory is off: ok")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="aiix-memory-tools-") as raw_root:
        root = Path(raw_root)
        _test_register_files_in_background(root / "register")
        _test_register_refusals(root / "refusals")
        _test_worker_failure_fallbacks(root / "fallbacks")
        _test_search(root / "search")
        _test_runtime_routing(root)
        _test_memory_off_hides_tools(root)
    print("memory tools test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
