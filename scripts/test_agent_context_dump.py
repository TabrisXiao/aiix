"""Exercise /agent.dump_context and /agent.dump_model_context.

The canonical dump must reproduce what the engine would assemble — including the
topic frame for a session running the topic context engine — and the model dump
must be the provider request that canonical context translates into.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from aiix.bootstrap import build_application
from aiix.domain.topics import TopicSummary
from aiix.inference_context import (
    build_session_model_payloads,
    dump_session_inference_context,
    dump_session_model_context,
    dump_session_topic_context,
)
from aiix.runtime.mock_gateway import MockModelGateway
from aiix.runtime.tool_gateway import DisabledToolGateway



def _path_messages(entry: dict) -> list[dict]:
    """Flatten a serialized snapshot's active path into its messages."""

    return [message for node in entry["path"] for message in node["messages"]]

def _application(root: Path):
    return build_application(
        data_root=root,
        model_gateway=MockModelGateway(),
        tool_gateway=DisabledToolGateway(),
    )


def _say(app, session, text: str, role: str = "user") -> None:
    app.session_service.save_message(
        session_id=session.session_id,
        runtime_id=session.main_runtime_id,
        role=role,
        origin="user" if role == "user" else "agent",
        content=text,
    )


def _main_entry(payload: list[dict], session) -> dict:
    return next(
        item
        for item in payload
        if item.get("runtime_id") == session.main_runtime_id
        or item.get("origin", {}).get("runtime_id") == session.main_runtime_id
    )


def _test_linear_dumps(root: Path) -> None:
    app = _application(root / "linear")
    session = app.session_service.create_session(title="Linear")
    _say(app, session, "first question")
    _say(app, session, "an answer", role="agent")
    _say(app, session, "second question")

    canonical_path = dump_session_inference_context(
        root / "linear", session.session_id, root / "out" / "canonical.json"
    )
    canonical = json.loads(canonical_path.read_text(encoding="utf-8"))
    entry = _main_entry(canonical, session)
    texts = [message["content"] for message in _path_messages(entry)]
    # A linear session shows the whole transcript and carries no topic blocks.
    assert "first question" in texts and "second question" in texts
    assert not [
        block for block in (entry["prompt"] + entry["graph"]) if block["kind"].startswith("topic_")
    ]

    model_path = dump_session_model_context(
        root / "linear", session.session_id, root / "out" / "model.json"
    )
    payloads = json.loads(model_path.read_text(encoding="utf-8"))
    request = _main_entry(payloads, session)["request"]
    # The provider shape, not the canonical record: an OpenAI messages array whose
    # first entry is the rendered system prompt.
    assert request["model"] == entry["target"]["model"]
    assert request["messages"][0]["role"] == "system"
    assert "working area" in request["messages"][0]["content"].casefold()
    assert [item["role"] for item in request["messages"][1:]][:1] == ["system"]
    assert any(
        item.get("content") == "second question" for item in request["messages"]
    )
    assert "sys" not in request["messages"][0]
    assert "instructions" not in request


def _test_topic_dump_uses_the_active_thread(root: Path) -> None:
    app = _application(root / "topic")
    session = app.session_service.create_session(
        title="Topics", session_config={"engine": "topic_context_engine"}
    )
    app.topic_service.ensure_seeded(
        session.session_id, title="Data pipeline", abstract="Ingestion design."
    )
    _say(app, session, "how should ingestion batch records?")
    app.topic_service.apply_pivot(
        session.session_id,
        title="Schema validation",
        abstract="Choosing a validation approach.",
        summary=TopicSummary(
            goal="Batching.", approach="Sized to the limit.", results="Batches of 500."
        ),
        completion="done",
        turn_signature="sig_turn_1",
        confidence=0.82,
    )
    _say(app, session, "which validation library?")

    canonical_path = dump_session_inference_context(
        root / "topic", session.session_id, root / "out" / "topic_canonical.json"
    )
    canonical = json.loads(canonical_path.read_text(encoding="utf-8"))
    entry = _main_entry(canonical, session)
    texts = [message["content"] for message in _path_messages(entry)]

    # Converted to canonical form through the topic frame: only the active topic's
    # thread is present, and the folded topic arrives as an index line instead.
    assert "which validation library?" in texts
    assert "how should ingestion batch records?" not in texts
    kinds = [block["kind"] for block in (entry["prompt"] + entry["graph"])]
    assert "topic_index" in kinds
    index = next(
        block["content"] for block in (entry["prompt"] + entry["graph"]) if block["kind"] == "topic_index"
    )
    assert "Data pipeline" in index
    guidance = [
        block["content"]
        for block in (entry["prompt"] + entry["graph"])
        if block["kind"] == "topic_guidance"
    ]
    assert guidance and "pivoted" in guidance[0]

    # The model dump renders the same frame into the provider request.
    model_path = dump_session_model_context(
        root / "topic", session.session_id, root / "out" / "topic_model.json"
    )
    payloads = json.loads(model_path.read_text(encoding="utf-8"))
    request = _main_entry(payloads, session)["request"]
    system_text = request["messages"][0]["content"]
    assert "OTHER TOPICS" in system_text
    assert "TOPIC CONTEXT" in system_text
    body = json.dumps(request)
    assert "which validation library?" in body
    assert "how should ingestion batch records?" not in body


def _test_model_dump_follows_the_selected_adapter(root: Path) -> None:
    app = _application(root / "adapter")
    catalog = json.loads(
        (Path("src/aiix/config/default_config.json")).read_text(encoding="utf-8")
    )["core"]["models"]
    anthropic_model = next(
        (
            name
            for name, backend in catalog.items()
            if backend.get("adapter_type") == "anthropic"
        ),
        None,
    )
    assert anthropic_model, "the bundled catalog must offer an Anthropic model"
    session = app.session_service.create_session(
        title="Anthropic", session_config={"model": anthropic_model}
    )
    _say(app, session, "hello there")

    payloads = build_session_model_payloads(root / "adapter", session.session_id)
    request = _main_entry(payloads, session)["request"]
    # Anthropic carries the system prompt beside the messages, not inside them.
    assert isinstance(request["system"], str) and request["system"].strip()
    assert "max_tokens" in request
    assert all(item["role"] in {"user", "assistant"} for item in request["messages"])
    assert _main_entry(payloads, session)["adapter_type"] == "anthropic"


def _test_topic_context_dump(root: Path) -> None:
    """Dump the topic frame, and refuse - without writing - on other engines."""

    app = _application(root / "topic_dump")
    session = app.session_service.create_session(
        title="Topics", session_config={"engine": "topic_context_engine"}
    )
    app.topic_service.ensure_seeded(
        session.session_id, title="Data pipeline", abstract="Ingestion design."
    )
    _say(app, session, "how should ingestion batch records?")
    app.topic_service.apply_pivot(
        session.session_id,
        title="Schema validation",
        abstract="Choosing a validation approach.",
        summary=TopicSummary(
            goal="Batching.", approach="Sized to the limit.", results="Batches of 500."
        ),
        completion="done",
        turn_signature="sig_turn_1",
        confidence=0.82,
    )
    _say(app, session, "which validation library?")
    linear = app.session_service.create_session(title="Linear")
    _say(app, linear, "hello")

    written = dump_session_topic_context(
        root / "topic_dump", session.session_id, root / "out" / "topic_ctx.json"
    )
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload["engine"] == "topic_context_engine"
    # The frame is what the engine hands the model: only the active topic's
    # thread, with the folded topic reduced to an index line.
    assert payload["replayed_turn_signature"] == "sig_turn_1"
    kinds = [block["kind"] for block in payload["frame"]["parts"]]
    assert "topic_index" in kinds and "topic_guidance" in kinds
    index = next(
        block["content"]
        for block in payload["frame"]["parts"]
        if block["kind"] == "topic_index"
    )
    assert "Data pipeline" in index
    threads = [message["content"] for message in payload["thread"]]
    assert threads == ["which validation library?"]
    assert payload["frame"]["thread_message_ids"]
    # The stored graph behind the frame travels with it, both topics included.
    titles = {
        node["title"]
        for node in payload["state"]["nodes"].values()
        if node["kind"] == "topic"
    }
    assert titles == {"Data pipeline", "Schema validation"}
    assert payload["frame"]["active_topic_id"] == payload["state"]["focus_id"]

    # Any other engine has no frame to show, and must leave no file behind.
    refused = root / "out" / "never_written.json"
    try:
        dump_session_topic_context(root / "topic_dump", linear.session_id, refused)
    except ValueError as error:
        assert "topic_context_engine" in str(error)
    else:
        raise AssertionError("a non-topic session must not be dumped")
    assert not refused.exists()


def _test_topic_dump_command_defaults_its_path() -> None:
    """The command runs with no argument, defaulting the destination."""

    from aiix_interface.commands import (
        CommandContext,
        DEFAULT_TOPIC_CONTEXT_DUMP,
        build_default_registry,
    )

    registry = build_default_registry()
    command = registry.get("debug.dump_topic_context")
    assert command is not None

    seen: list[Path] = []

    class _Protocol:
        session_id = "sess_x"

        def dump_topic_context(self, destination: Path) -> Path:
            seen.append(destination)
            return destination

    def _run(argument: str) -> None:
        seen.clear()
        response = command.handler(
            CommandContext(
                protocol=_Protocol(),
                name="debug.dump_topic_context",
                argument=argument,
                raw_input=f"/debug.dump_topic_context {argument}".strip(),
            )
        )
        assert response.status["code"] == "TOPIC_CONTEXT_DUMPED", response.status

    _run("")
    assert seen == [Path.cwd() / DEFAULT_TOPIC_CONTEXT_DUMP], seen
    assert DEFAULT_TOPIC_CONTEXT_DUMP == "_topic_ctx.json"

    # An explicit path wins, quoted or bare.
    _run("elsewhere/frame.json")
    assert seen == [Path("elsewhere/frame.json")], seen
    _run('"quoted path/frame.json"')
    assert seen == [Path("quoted path/frame.json")], seen


def _test_commands_require_a_path() -> None:
    from aiix_interface.commands import build_default_registry

    registry = build_default_registry()
    names = {command.name for command in registry.all()}
    assert {"agent.dump_context", "agent.dump_model_context"} <= names

    class _Protocol:
        session_id = "sess_x"

        def dump_context(self, destination):
            raise AssertionError("must not run without a path")

        def dump_model_context(self, destination):
            raise AssertionError("must not run without a path")

    from aiix_interface.commands import CommandContext

    for name in ("agent.dump_context", "agent.dump_model_context"):
        command = registry.get(name)
        assert command is not None
        response = command.handler(
            CommandContext(
                protocol=_Protocol(),
                name=name,
                argument="",
                raw_input=f"/{name}",
            )
        )
        assert response.status["code"] == "INVALID_ARGUMENT"
        assert "requires a path" in response.status["detail"]


def _test_commands_through_the_interface() -> None:
    """Type both commands at the protocol the CLI and TUI share."""

    import os
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from inproc_harness import InProcApp  # noqa: E402

    # The frontend-side store, not the backend's: the gateway client reads it with
    # a (service, name) pair.
    from aiix_interface import InMemorySecretStore, InterfaceConfig

    original_home = os.environ.get("AIIX_HOME")
    original_cwd = Path.cwd()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        app = InProcApp(InterfaceConfig.load(), secret_store=InMemorySecretStore())
        os.chdir(temp_dir)
        try:
            app.start()
        finally:
            os.chdir(original_cwd)
        try:
            protocol = app.protocol
            canonical_path = Path(temp_dir) / "dumps" / "canonical.json"
            model_path = Path(temp_dir) / "dumps" / "model.json"

            canonical = protocol.handle_input(
                f'/agent.dump_context "{canonical_path}"'
            )
            assert canonical.status["code"] == "CONTEXT_DUMPED"
            assert Path(canonical.data["path"]) == canonical_path.resolve()
            written = json.loads(canonical_path.read_text(encoding="utf-8"))
            assert written and "prompt" in written[0]

            model = protocol.handle_input(
                f'/agent.dump_model_context "{model_path}"'
            )
            assert model.status["code"] == "MODEL_CONTEXT_DUMPED"
            payloads = json.loads(model_path.read_text(encoding="utf-8"))
            assert payloads and "request" in payloads[0]
            assert "messages" in payloads[0]["request"]

            missing = protocol.handle_input("/agent.dump_model_context")
            assert missing.status["code"] == "INVALID_ARGUMENT"
        finally:
            app.stop()
            os.chdir(original_cwd)
            if original_home is None:
                os.environ.pop("AIIX_HOME", None)
            else:
                os.environ["AIIX_HOME"] = original_home


def _test_dump_reports_each_agent_area_tool_surface(root: Path) -> None:
    """The dump must advertise what the model saw, not a generic registry.

    A subagent draws from a different registry than its parent and is then
    narrowed by its working area's tool groups. An `internet_researcher` subagent
    therefore sees the three internet tools and nothing else - no shell, no
    apply_patch - while the main agent keeps delegation and the topic tools.
    """

    app = _application(root / "areas")
    session = app.session_service.create_session(title="Areas")
    _say(app, session, "how's the weather tomorrow in San Diego?")
    subagent = app.session_service.create_agent(
        session.session_id,
        agent_area="internet_researcher",
        parent_runtime_id=session.main_runtime_id,
        task_name="san_diego_weather",
        appended_message="Find tomorrow's forecast for San Diego.",
    )

    payloads = build_session_model_payloads(root / "areas", session.session_id)
    def _names(item: dict) -> set[str]:
        # Tool shape is adapter-specific: flat for the responses API, nested
        # under "function" for chat completions.
        return {
            tool.get("name") or tool["function"]["name"]
            for tool in item["request"]["tools"]
        }

    surfaces = {item["runtime_id"]: _names(item) for item in payloads}

    child = surfaces[subagent.runtime_id]
    assert child == {"web_search", "web_fetch", "artifact_read"}, child

    parent = surfaces[session.main_runtime_id]
    assert "start_subagent" in parent
    assert "shell_command" not in parent
    assert not parent & {"web_search", "web_fetch", "artifact_read"}
    assert "apply_patch" not in parent


def main() -> int:
    _test_commands_require_a_path()
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        _test_linear_dumps(root)
        _test_topic_dump_uses_the_active_thread(root)
        _test_model_dump_follows_the_selected_adapter(root)
        _test_dump_reports_each_agent_area_tool_surface(root)
        _test_topic_context_dump(root)
    _test_topic_dump_command_defaults_its_path()
    _test_commands_through_the_interface()
    print("agent context dumps: canonical, topic-aware, and provider-facing: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
