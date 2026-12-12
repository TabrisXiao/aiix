"""Verify internet isolation, SSRF policy, artifacts, and parallel requests."""

from __future__ import annotations

import socket
import json
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_application  # noqa: E402
from aiix.config.agent_areas import AgentAreaRegistry  # noqa: E402
from aiix.runtime.internet_access import (  # noqa: E402
    HttpResponse,
    InternetAccessError,
    InternetAccessPolicy,
    InternetAccessService,
    SafeHttpClient,
)
from aiix.runtime.mock_gateway import MockModelGateway  # noqa: E402
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall  # noqa: E402
from aiix.runtime.tool_gateway import DisabledToolGateway  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


class _FakeHttp:
    def get(self, url: str, **_kwargs) -> HttpResponse:
        # "/long" stands in for a real page: more text than one preview window,
        # with the part worth reading sitting past the site navigation.
        body = (
            b"<html><body><p>" + b"Toggle navigation HOME FORECAST " * 40
            + b"</p><p>The fact worth reading.</p></body></html>"
            if url.endswith("/long")
            else b"<html><body><h1>Public title</h1><script>steal()</script>"
            b"<p>Visible untrusted text.</p></body></html>"
        )
        return HttpResponse(
            status=200,
            final_url=url,
            headers={"content-type": "text/html; charset=utf-8"},
            body=body,
        )


class _ParallelFakeHttp(_FakeHttp):
    """Keep the first origin pair active while the next requests are admitted."""

    def __init__(self) -> None:
        self._first_pair = threading.Barrier(2)

    def get(self, url: str, **kwargs) -> HttpResponse:
        _ = kwargs
        self._first_pair.wait(timeout=2)
        time.sleep(0.1)
        return super().get(url)


class _InternetResearchGateway(MockModelGateway):
    """Drive one main -> internet child -> main flow deterministically."""

    def complete_context(self, context) -> ModelResponse:  # noqa: ANN001
        area = context.origin.agent_area
        tool_results = [
            message for message in context.messages if message.kind == "tool_result"
        ]
        if area == "internet_researcher":
            if not tool_results:
                return ModelResponse(
                    content="Fetching an authoritative page.",
                    tool_calls=[
                        RequestedToolCall(
                            id="sig_private_fetch",
                            name="web_fetch",
                            arguments={"url": "https://example.com/research"},
                        )
                    ],
                )
            if tool_results[-1].name == "web_fetch":
                payload = json.loads(tool_results[-1].content)
                artifact_id = payload["output"]["artifact_id"]
                return ModelResponse(
                    content="Reading the private extracted artifact.",
                    tool_calls=[
                        RequestedToolCall(
                            id="sig_private_read",
                            name="artifact_read",
                            arguments={"artifact_id": artifact_id},
                        )
                    ],
                )
            return ModelResponse(
                content=(
                    "CRITICAL STEPS:\n- Cross-checked the fetched text.\n"
                    "RESULT:\nThe public title is supported by the fetched page.\n"
                    "REFERENCES:\n- https://example.com/research\n"
                    "CONFIDENCE:\n0.9"
                )
            )

        if any(message.origin == "subagent" for message in context.messages):
            return ModelResponse(content="Internet research complete.")
        return ModelResponse(
            content="Delegating internet research.",
            tool_calls=[
                RequestedToolCall(
                    id="sig_delegate_internet",
                    name="start_subagent",
                    arguments={
                        "area": "internet_researcher",
                        "task_name": "check public title",
                        "task": "Fetch the example research page and report its title.",
                    },
                )
            ],
        )


class _ParallelInternetResearchGateway(MockModelGateway):
    """Issue one batch that exceeds the per-origin active-operation limit."""

    def complete_context(self, context) -> ModelResponse:  # noqa: ANN001
        tool_results = [
            message for message in context.messages if message.kind == "tool_result"
        ]
        if context.origin.agent_area == "internet_researcher":
            if not tool_results:
                return ModelResponse(
                    content="Fetching four pages in parallel.",
                    tool_calls=[
                        RequestedToolCall(
                            id=f"sig_parallel_fetch_{index}",
                            name="web_fetch",
                            arguments={"url": f"https://example.com/{index}"},
                        )
                        for index in range(4)
                    ],
                )
            assert len(tool_results) == 4
            return ModelResponse(
                content=(
                    "CRITICAL STEPS:\n- Fetched all four pages.\n"
                    "RESULT:\nAll parallel fetches completed.\n"
                    "REFERENCES:\n- https://example.com\n"
                    "CONFIDENCE:\n1.0"
                )
            )
        if any(message.origin == "subagent" for message in context.messages):
            return ModelResponse(content="Parallel internet research complete.")
        return ModelResponse(
            content="Delegating parallel internet research.",
            tool_calls=[
                RequestedToolCall(
                    id="sig_delegate_parallel_internet",
                    name="start_subagent",
                    arguments={
                        "area": "internet_researcher",
                        "task_name": "parallel fetch admission",
                        "task": "Fetch four same-origin pages in parallel.",
                    },
                )
            ],
        )


def _exercise_private_runtime(root: Path) -> None:
    config = InterfaceConfig.default(workspace=root / "orchestrated")
    app = InProcApp(config, model_gateway=_InternetResearchGateway())
    session_id = app.start()
    try:
        app.context.internet_access._http = _FakeHttp()  # noqa: SLF001
        app.protocol.handle_input("research online")
        assert app.wait_for(
            lambda event: (
                event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                and getattr(event.payload, "content", "")
                == "Internet research complete."
            ),
            timeout=10,
        )
        assert app.wait_for_type(InterfaceEndpoint.PortDataType.SUBAGENT_COMPLETED)
        session = app.context.session_service.get_session(session_id)
        children = [
            agent
            for runtime_id, agent in session.agents.items()
            if runtime_id != session.main_runtime_id
        ]
        assert len(children) == 1
        child = children[0]
        assert child.agent_area == "internet_researcher"
        assert any(
            message.kind == "tool_result" and "Visible untrusted text" in message.content
            for message in child.messages
        )
        with app._lock:  # noqa: SLF001
            events = tuple(app.events)
        assert not any(
            event.data_type
            in {
                InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED,
                InterfaceEndpoint.PortDataType.TOOL_STARTED,
                InterfaceEndpoint.PortDataType.TOOL_COMPLETED,
                InterfaceEndpoint.PortDataType.TOOL_FAILED,
                InterfaceEndpoint.PortDataType.AGENT_MESSAGE,
            }
            and getattr(event.payload, "runtime_id", None) == child.runtime_id
            for event in events
        ), "internet child details must never be broadcast to the frontend"
        artifact_dirs = list(
            (root / "orchestrated" / "sessions" / session_id / "temp").glob("web_*")
        )
        assert len(artifact_dirs) == 1
        assert (artifact_dirs[0] / "content.txt").exists()
    finally:
        app.stop()


def _exercise_parallel_runtime(root: Path) -> None:
    config = InterfaceConfig.default(workspace=root / "parallel-orchestrated")
    app = InProcApp(config, model_gateway=_ParallelInternetResearchGateway())
    session_id = app.start()
    try:
        app.context.internet_access._http = _ParallelFakeHttp()  # noqa: SLF001
        app.protocol.handle_input("research four pages")
        assert app.wait_for(
            lambda event: (
                event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
                and getattr(event.payload, "content", "")
                == "Parallel internet research complete."
            ),
            timeout=10,
        ), "parallel same-origin fetch batch did not complete"
        session = app.context.session_service.get_session(session_id)
        child = next(
            agent
            for runtime_id, agent in session.agents.items()
            if runtime_id != session.main_runtime_id
        )
        results = [
            message
            for message in child.messages
            if message.kind == "tool_result" and message.name == "web_fetch"
        ]
        assert len(results) == 4
        artifacts = list(
            (
                root
                / "parallel-orchestrated"
                / "sessions"
                / session_id
                / "temp"
            ).glob("web_*")
        )
        assert len(artifacts) == 4
    finally:
        app.stop()


def main() -> int:
    policy = InternetAccessPolicy()
    assert policy.request_timeout_seconds == 30.0
    client = SafeHttpClient(policy)
    for blocked in (
        "file:///etc/passwd",
        "http://user:pass@example.com/",
        "http://localhost/",
        "http://example.com:8080/",
    ):
        try:
            client.get(blocked)
        except InternetAccessError:
            pass
        else:
            raise AssertionError(f"unsafe URL was accepted: {blocked}")

    private_answer = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80)),
    ]
    with patch("socket.getaddrinfo", return_value=private_answer):
        try:
            client.get("http://example.test/")
        except InternetAccessError as exc:
            assert "non-public" in str(exc)
        else:
            raise AssertionError("loopback DNS answer was accepted")

    mixed_answer = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80)),
    ]
    with patch("socket.getaddrinfo", return_value=mixed_answer):
        try:
            client.get("http://example.test/")
        except InternetAccessError as exc:
            assert "non-public" in str(exc)
        else:
            raise AssertionError("mixed public/private DNS answer was accepted")

    timeout_client = SafeHttpClient(
        InternetAccessPolicy(request_timeout_seconds=0.01)
    )

    def slow_request(*_args, **_kwargs) -> HttpResponse:
        time.sleep(0.02)
        return HttpResponse(200, "https://example.com/", {}, b"ok")

    with patch.object(timeout_client, "_request_once", side_effect=slow_request):
        try:
            timeout_client.get("https://example.com/")
        except InternetAccessError as exc:
            assert "0.01-second timeout" in str(exc)
        else:
            raise AssertionError("website request exceeded its total timeout")

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)

        def artifact_root(session_id: str | None) -> Path:
            assert session_id
            return root / "sessions" / session_id / "temp"

        from aiix.security.secret_store import InMemorySecretStore

        service = InternetAccessService(
            artifact_root,
            InMemorySecretStore(),
            policy,
        )
        service._http = _FakeHttp()  # noqa: SLF001
        context = ToolExecutionContext(
            signature="sig_fetch",
            session_id="sess_a",
        )
        fetched = service.web_fetch({"url": "https://example.com/page"}, context)
        assert fetched.success
        artifact_id = str(fetched.output["artifact_id"])
        content_path = Path(str(fetched.output["path"]))
        assert content_path == root / "sessions" / "sess_a" / "temp" / artifact_id / "content.txt"
        assert content_path.read_text(encoding="utf-8") == (
            "Public title\nVisible untrusted text."
        )
        assert fetched.output["trust"] == "untrusted_internet_content"
        assert "preview" not in fetched.output

        # The preview must be byte-for-byte what the equivalent artifact_read
        # returns, so an agent can trust it instead of re-reading to confirm.
        previewed = service.web_fetch(
            {"url": "https://example.com/page", "preview": True}, context
        )
        assert previewed.success
        mirror = service.artifact_read(
            {
                "artifact_id": str(previewed.output["artifact_id"]),
                "offset": 0,
                "limit": 500,
            },
            context,
        )
        assert previewed.output["preview"] == mirror.output
        assert previewed.output["preview"]["content"] == (
            "Public title\nVisible untrusted text."
        )
        # This page is shorter than the window, so the sniff is the whole text.
        assert previewed.output["preview"]["eof"] is True

        # The window is fixed: a caller cannot widen it by asking.
        long_body = service.web_fetch(
            {"url": "https://example.com/long", "preview": True}, context
        )
        assert long_body.output["content_bytes"] > 500
        assert long_body.output["preview"]["bytes_read"] == 500
        assert long_body.output["preview"]["next_offset"] == 500
        assert long_body.output["preview"]["eof"] is False

        # Absent means off, and so does anything that is not a true flag.
        for ignored in (False, None, 500, "no"):
            assert "preview" not in service.web_fetch(
                {"url": "https://example.com/page", "preview": ignored}, context
            ).output
        # A boolean sent as a string is still a boolean.
        assert "preview" in service.web_fetch(
            {"url": "https://example.com/page", "preview": "true"}, context
        ).output

        read = service.artifact_read(
            {"artifact_id": artifact_id, "offset": 0, "limit": 12},
            context,
        )
        assert read.success
        assert read.output["content"] == "Public title"
        assert read.output["eof"] is False
        denied = service.artifact_read(
            {"artifact_id": artifact_id},
            ToolExecutionContext(signature="sig_other", session_id="sess_b"),
        )
        assert not denied.success
        traversal = service.artifact_read(
            {"artifact_id": "../sess_a"},
            context,
        )
        assert not traversal.success

        search = service.web_search({"query": "aiix"}, context)
        assert not search.success
        assert "brave_search_api_key" in str(search.error)

        def fetch_one(index: int) -> str:
            result = service.web_fetch(
                {"url": f"https://example.com/{index}"},
                ToolExecutionContext(
                    signature=f"sig_{index}",
                    session_id="sess_parallel",
                ),
            )
            assert result.success, result.error
            return str(result.output["artifact_id"])

        with ThreadPoolExecutor(max_workers=8) as executor:
            artifact_ids = list(executor.map(fetch_one, range(16)))
        assert len(set(artifact_ids)) == 16

        app = build_application(
            data_root=root / "app",
            model_gateway=MockModelGateway(),
            tool_gateway=DisabledToolGateway(),
        )
        try:
            main_engine = app.main_agent_runtime_factory(
                app.session_service.create_session(title="Tool surface")
            )
            subagent_engine = app.subagent_service._runtime_factory()  # noqa: SLF001
            assert "web_search" not in {
                item.name for item in main_engine.list_tool_definitions("general")
            }
            assert {
                item.name
                for item in subagent_engine.list_tool_definitions("internet_researcher")
            } == {"web_search", "web_fetch", "artifact_read"}
            assert "shell_command" not in {
                item.name
                for item in subagent_engine.list_tool_definitions("internet_researcher")
            }
            assert "web_search" not in {
                item.name
                for item in subagent_engine.list_tool_definitions("coder")
            }
            assert AgentAreaRegistry().get_area("internet_researcher").audiences == {
                "subagent"
            }
            assert {item.name for item in app.internet_tool_registry.list_definitions()} == {
                "web_search",
                "web_fetch",
                "artifact_read",
            }
            assert "web_search" not in {
                item.name for item in app.exec_tool_registry.list_definitions()
            }
            main_engine.stop()
            subagent_engine.stop()
        finally:
            app.stop()

        _exercise_private_runtime(root)
        _exercise_parallel_runtime(root)

    print("internet isolation, SSRF, artifacts, and parallel request checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
