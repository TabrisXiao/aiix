"""Test InterfaceProtocol parsing, command execution, and structured results.

Covers the three input classes and the structured JSON contract:

- plain text          -> conversation dispatched to the orchestration layer (ack)
- `/command`          -> internal command (executed, or UNKNOWN_COMMAND)
- `!command`          -> terminal command run in the local shell
- `//` escape         -> literal message starting with `/`
- every result is an InterfaceResponse with status + message sections
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix_interface import (  # noqa: E402
    EventBus,
    GatewayClient,
    InMemorySecretStore,
    InputKind,
    InterfaceConfig,
    InterfaceProtocol,
)
from aiix.orchestration.event_contract import (  # noqa: E402
    RunMessage,
    Source,
    StreamChunk,
    ToolStarted,
    build_workflow_package,
)
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage  # noqa: E402
from aiix_interface.config import bundled_config_text  # noqa: E402
from aiix_interface.commands import command_response  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def _assert_sections(response) -> None:
    payload = response.to_dict()
    for section in ("schema_version", "kind", "input", "status", "message", "data"):
        assert section in payload, f"response JSON missing section: {section}"
    assert "ok" in payload["status"] and "code" in payload["status"]
    assert "role" in payload["message"] and "text" in payload["message"]


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("ANTHROPIC_API_KEY", None)
        config = InterfaceConfig.load()
        secret_store = InMemorySecretStore()
        app = InProcApp(config, secret_store=secret_store)
        client = app.client
        protocol = app.protocol
        original_workspace = Path.cwd()
        os.chdir(temp_dir)
        try:
            app.start()
        finally:
            os.chdir(original_workspace)
        try:
            active_session = app.context.session_service.get_session(client.session_id)
            main_runtime_id = active_session.main_runtime_id
            assert Path(
                active_session.agents[active_session.main_runtime_id].workspace
            ).resolve() == Path(temp_dir).resolve()

            # Debug context dumping includes one canonical context per agent and
            # defaults to ./ctx.json.
            nested_agent = app.context.session_service.create_agent(
                client.session_id,
                agent_area="software_engineering",
                parent_runtime_id=main_runtime_id,
                task_name="debug dump coverage",
                agent_config={
                    "agent_area": "software_engineering",
                    "enable_memory": False,
                },
            )
            original_cwd = Path.cwd()
            os.chdir(temp_dir)
            try:
                default_dump = protocol.handle_input("/debug.context.dump")
            finally:
                os.chdir(original_cwd)
            default_dump_path = Path(temp_dir) / "ctx.json"
            assert default_dump.status["code"] == "CONTEXT_DUMPED"
            assert Path(default_dump.data["path"]) == default_dump_path
            dumped = json.loads(default_dump_path.read_text(encoding="utf-8"))
            assert isinstance(dumped, list) and len(dumped) == 2
            contexts_by_agent = {
                context["origin"]["runtime_id"]: context for context in dumped
            }
            assert set(contexts_by_agent) == {main_runtime_id, nested_agent.runtime_id}
            for canonical in contexts_by_agent.values():
                assert canonical["origin"]["session_id"] == client.session_id
                assert "prompt" in canonical
                assert "path" in canonical
                assert "tools" in canonical
                assert "provider_request" not in canonical
                assert all("sys" in message for node in canonical["path"] for message in node["messages"])
            assert {
                tool["name"]
                for tool in contexts_by_agent[main_runtime_id]["tools"]
            } == {
                "start_subagent",
                "shell_command",
                "shell_job_cancel",
                "shell_job_read",
                "shell_job_status",
                "shell_job_wait",
                "topic_close",
                "context_expand",
                "topic_return",
                "memory_register",
                "memory_search",
                "recall_context",
                "aiix_guide",
            }
            assert {
                tool["name"]
                for tool in contexts_by_agent[nested_agent.runtime_id]["tools"]
            } == {
                "apply_patch",
                "shell_command",
                "shell_job_cancel",
                "shell_job_read",
                "shell_job_status",
                "shell_job_wait",
                "yield_control",
            }

            explicit_dump_path = Path(temp_dir) / "context dumps" / "current.json"
            explicit_dump = protocol.handle_input(
                f'/debug.context.dump "{explicit_dump_path}"'
            )
            assert explicit_dump.status["code"] == "CONTEXT_DUMPED"
            assert Path(explicit_dump.data["path"]) == explicit_dump_path
            assert explicit_dump_path.is_file()
            print("debug context dump command: ok")

            history_protocol = InterfaceProtocol(
                client,
                history_provider=lambda: "you> first line\naiix> second line",
            )
            original_cwd = Path.cwd()
            os.chdir(temp_dir)
            try:
                default_history_dump = history_protocol.handle_input(
                    "/debug.history.dump"
                )
            finally:
                os.chdir(original_cwd)
            default_history_path = Path(temp_dir) / "chat.txt"
            assert default_history_dump.status["code"] == "HISTORY_DUMPED"
            assert Path(default_history_dump.data["path"]) == default_history_path
            assert default_history_path.read_text(encoding="utf-8") == (
                "you> first line\naiix> second line\n"
            )

            explicit_history_path = Path(temp_dir) / "history dumps" / "chat log.txt"
            explicit_history_dump = history_protocol.handle_input(
                f'/debug.history.dump "{explicit_history_path}"'
            )
            assert explicit_history_dump.status["code"] == "HISTORY_DUMPED"
            assert Path(explicit_history_dump.data["path"]) == explicit_history_path
            assert explicit_history_path.read_text(encoding="utf-8") == (
                "you> first line\naiix> second line\n"
            )

            explicit_bundle_path = Path(temp_dir) / "debug bundles" / "current"
            explicit_bundle = history_protocol.handle_input(
                f'/debug.dump "{explicit_bundle_path}"'
            )
            assert explicit_bundle.status["code"] == "DEBUG_DUMPED"
            assert Path(explicit_bundle.data["path"]) == explicit_bundle_path
            explicit_files = {
                name: Path(path)
                for name, path in explicit_bundle.data["files"].items()
            }
            assert explicit_files["session"].name == "session.json"
            assert explicit_files["config"].name == "config.json"
            assert explicit_files["history"].name == "chat.txt"
            assert json.loads(explicit_files["session"].read_text(encoding="utf-8"))[
                "session_id"
            ] == client.session_id
            assert json.loads(explicit_files["config"].read_text(encoding="utf-8"))
            assert explicit_files["history"].read_text(encoding="utf-8") == (
                "you> first line\naiix> second line\n"
            )

            original_cwd = Path.cwd()
            os.chdir(temp_dir)
            try:
                default_bundle = history_protocol.handle_input("/debug.dump")
            finally:
                os.chdir(original_cwd)
            default_bundle_path = Path(temp_dir) / client.session_id
            assert default_bundle.status["code"] == "DEBUG_DUMPED"
            assert Path(default_bundle.data["path"]) == default_bundle_path
            assert (default_bundle_path / "session.json").is_file()
            assert (default_bundle_path / "config.json").is_file()
            assert (default_bundle_path / "chat.txt").is_file()
            assert (
                protocol.handle_input("/debug.history.dump").status["code"]
                == "COMMAND_FAILED"
            )
            assert protocol.handle_input("/debug.dump").status["code"] == "COMMAND_FAILED"
            print("debug history + bundle dump commands: ok")

            # Dynamic core tool commands expose the complete execution registry.
            session_path = app.context.storage.layout.session_path(client.session_id)
            before_discovery = session_path.read_bytes()
            listed_tools = protocol.handle_input("/core.list_tool_call")
            assert listed_tools.status["code"] == "TOOL_CALLS_LISTED"
            assert [tool["name"] for tool in listed_tools.data["tools"]] == [
                "aiix_guide",
                "apply_patch",
                "context_expand",
                "shell_command",
                "shell_job_cancel",
                "shell_job_read",
                "shell_job_status",
                "shell_job_wait",
                "start_subagent",
                "topic_close",
                "topic_return",
            ]
            assert listed_tools.data["tools"][3]["positional_arguments"] == [
                {"name": "command", "required": True, "type": "string"},
                {
                    "name": "working_directory",
                    "required": False,
                    "type": "string",
                },
                {"name": "mode", "required": False, "type": "string"},
                {
                    "name": "max_runtime_seconds",
                    "required": False,
                    "type": "number",
                },
                {"name": "name", "required": False, "type": "string"},
            ]
            assert session_path.read_bytes() == before_discovery
            assert (
                protocol.handle_input("/core.list_tool_call extra").status["code"]
                == "INVALID_ARGUMENT"
            )
            assert (
                protocol.handle_input(
                    "/core.tool_call.not_implemented ignored"
                ).status["code"]
                == "UNKNOWN_COMMAND"
            )
            assert (
                protocol.handle_input("/core.tool_call.shell_command").status["code"]
                == "INVALID_ARGUMENT"
            )
            assert session_path.read_bytes() == before_discovery

            session_before_tools = app.context.session_service.get_session(
                client.session_id
            )
            main_before_tools = session_before_tools.agents[
                session_before_tools.main_runtime_id
            ]
            main_message_count = len(main_before_tools.messages)
            initial_runtime_ids = set(session_before_tools.agents)

            patch_call = protocol.handle_input(
                '/core.tool_call.apply_patch "*** Begin Patch\n'
                "*** Add File: direct-core-tool.txt\n"
                "+created by direct core invocation\n"
                '*** End Patch"'
            )
            assert patch_call.status["code"] == "TOOL_CALL_COMPLETED"
            assert (Path(temp_dir) / "direct-core-tool.txt").read_text(
                encoding="utf-8"
            ) == "created by direct core invocation\n"

            shell_call = protocol.handle_input(
                '/core.tool_call.shell_command "echo CORE_DIRECT_TOOL"'
            )
            assert shell_call.status["code"] == "TOOL_CALL_COMPLETED"
            assert shell_call.data["session_recorded"] is True
            assert shell_call.data["agent_transcript_recorded"] is False
            assert "CORE_DIRECT_TOOL" in shell_call.data["result"]["output"]["stdout"]

            failed_call = protocol.handle_input(
                '/core.tool_call.shell_command "aiix_command_that_does_not_exist"'
            )
            assert failed_call.status["code"] == "TOOL_CALL_FAILED"

            delegated_call = protocol.handle_input(
                "/core.tool_call.start_subagent software_engineering "
                '"direct command subagent" '
                '"Inspect direct command persistence."'
            )
            assert delegated_call.status["code"] == "TOOL_CALL_COMPLETED"
            assert len(delegated_call.data["spawned_runtime_ids"]) == 1
            direct_subagent_runtime_id = delegated_call.data["spawned_runtime_ids"][0]

            session_after_tools = app.context.session_service.get_session(
                client.session_id
            )
            main_after_tools = session_after_tools.agents[
                session_after_tools.main_runtime_id
            ]
            assert len(main_after_tools.messages) == main_message_count
            assert len(session_after_tools.command_tool_calls) == 4
            assert [
                record.status for record in session_after_tools.command_tool_calls
            ] == ["completed", "completed", "failed", "completed"]
            assert set(session_after_tools.agents) == initial_runtime_ids | {
                direct_subagent_runtime_id
            }
            direct_subagent = session_after_tools.agents[direct_subagent_runtime_id]
            assert direct_subagent.messages
            assert "runs" not in direct_subagent.to_dict()
            assert direct_subagent.workspace == main_after_tools.workspace
            assert direct_subagent.metadata["created_by"] == {
                "kind": "command_tool_call",
                "command_call_id": delegated_call.data["command_call_id"],
            }
            assert session_after_tools.command_tool_calls[-1].spawned_runtime_ids == [
                direct_subagent_runtime_id
            ]

            after_tools_dump_path = Path(temp_dir) / "context-after-tools.json"
            after_tools_dump = protocol.handle_input(
                f'/debug.context.dump "{after_tools_dump_path}"'
            )
            assert after_tools_dump.status["code"] == "CONTEXT_DUMPED"
            after_contexts = json.loads(
                after_tools_dump_path.read_text(encoding="utf-8")
            )
            after_contexts_by_agent = {
                context["origin"]["runtime_id"]: context for context in after_contexts
            }
            assert direct_subagent_runtime_id in after_contexts_by_agent
            assert (
                after_contexts_by_agent[main_runtime_id]["path"]
                == contexts_by_agent[main_runtime_id]["path"]
            )
            assert "command_tool_calls" not in json.dumps(after_contexts)

            with client._inflight_lock:  # noqa: SLF001
                client._inflight.add("sig_busy_direct_tool_test")  # noqa: SLF001
            try:
                blocked_call = protocol.handle_input(
                    '/core.tool_call.shell_command "echo SHOULD_NOT_RUN"'
                )
            finally:
                with client._inflight_lock:  # noqa: SLF001
                    client._inflight.discard(  # noqa: SLF001
                        "sig_busy_direct_tool_test"
                    )
            assert blocked_call.status["code"] == "COMMAND_FAILED"
            assert len(
                app.context.session_service.list_command_tool_calls(
                    client.session_id
                )
            ) == 4
            print("direct core tool-call commands: ok")

            # Conversation input crosses the backend boundary as a typed addressed
            # package, not as a raw string or free-form dict.
            contract_bus = EventBus()
            contract_client = GatewayClient(
                config,
                contract_bus,
                secret_store=InMemorySecretStore(),
            )
            contract_client._session_id = "sess_protocol_contract"  # noqa: SLF001
            contract_protocol = InterfaceProtocol(contract_client)
            contract_response = contract_protocol.handle_input("typed contract")
            inbound = contract_bus.read_next(timeout=0.1)
            assert isinstance(inbound, PortPackage)
            assert inbound.data_type.value == "request.run.message"
            assert inbound.source is Source.FRONTEND
            assert inbound.session_id == "sess_protocol_contract"
            assert inbound.signature and inbound.signature.startswith("sig_")
            assert "request_id" not in inbound.data
            assert "turn_signature" not in inbound.data
            assert isinstance(inbound.payload, RunMessage)
            assert inbound.payload.content == "typed contract"
            assert contract_response.data["signature"] == inbound.signature
            print("language input to typed addressed package: ok")

            # Shared setup policy hides backend tool stdout/stderr while preserving
            # lifecycle events that let every frontend show running/finished/failed.
            stream_event = build_workflow_package(
                InterfaceEndpoint.PortDataType.STREAM_CHUNK,
                StreamChunk(
                    stream_id="stream_test",
                    signature="sig_tool_test",
                    channel="stdout",
                    content="hidden output",
                ),
                source=Source.ORCHESTRATOR,
            )
            started_event = build_workflow_package(
                InterfaceEndpoint.PortDataType.TOOL_STARTED,
                ToolStarted(
                    signature="sig_tool_test",
                    tool_name="shell_command",
                ),
                source=Source.ORCHESTRATOR,
            )
            assert config.suppress_tool_output is True
            assert config.tool_call_policy == "auto"
            assert contract_protocol.filter_output_item(stream_event) is None
            assert contract_protocol.filter_output_item(started_event) is started_event
            serialized_started = started_event.to_dict()
            assert serialized_started["data"]["payload"]["signature"] == "sig_tool_test"
            assert "tool_call_id" not in serialized_started["data"]["payload"]
            config.suppress_tool_output = False
            assert contract_protocol.filter_output_item(stream_event) is stream_event
            config.suppress_tool_output = True
            print("tool output suppression policy: ok")

            # The standalone parser exposes the same language contract to any
            # frontend before execution.
            parsed_command = protocol.parse_input("/model 2")
            assert parsed_command.kind is InputKind.INTERNAL_COMMAND
            assert parsed_command.command_name == "model"
            assert parsed_command.command_path == ("model",)
            assert parsed_command.argument == "2"
            parsed_subcommand = protocol.parse_input(
                "/secret.set claude_api_key value"
            )
            assert parsed_subcommand.command_name == "secret.set"
            assert parsed_subcommand.command_path == ("secret", "set")
            parsed_terminal = protocol.parse_input("!echo parser")
            assert parsed_terminal.kind is InputKind.TERMINAL_COMMAND
            assert parsed_terminal.content == "echo parser"
            parsed_escape = protocol.parse_input("//literal")
            assert parsed_escape.kind is InputKind.CONVERSATION
            assert parsed_escape.content == "/literal"
            assert parsed_escape.escaped is True
            print("standalone language parser: ok")

            # Frontends extend one shared registry instead of implementing their
            # own command parser or dispatch path.
            protocol.register_command(
                "echo",
                lambda ctx: command_response(ctx.raw_input, ctx.argument),
                "Echo a value.",
            )
            custom = protocol.handle_input("/echo shared-command")
            assert custom.kind == "internal_command"
            assert custom.message["text"] == "shared-command"
            assert any(command.name == "echo" for command in protocol.list_commands())
            print("shared command registry: ok")

            temp_help = protocol.handle_input("/temp")
            assert {
                item["name"] for item in temp_help.data["subcommands"]
            } == {"temp.status", "temp.cleanup"}
            temp_status = protocol.handle_input("/temp.status")
            assert temp_status.status["code"] == "TEMP_REQUESTED"
            temp_cleanup = protocol.handle_input("/temp.cleanup")
            assert temp_cleanup.directive == "interact"
            temp_confirmation = temp_cleanup.data["interaction"]
            assert [option["label"] for option in temp_confirmation["options"]] == [
                "approve",
                "deny",
            ]
            cancelled_temp = protocol.resolve_confirmation(
                temp_confirmation["id"],
                False,
            )
            assert cancelled_temp.status["code"] == "CANCELLED"
            confirmed_temp = protocol.handle_input("/temp.cleanup")
            accepted_temp = protocol.resolve_confirmation(
                confirmed_temp.data["interaction"]["id"],
                True,
            )
            assert accepted_temp.status["code"] == "TEMP_CLEANUP_REQUESTED"
            print("temp status + confirmed cleanup contract: ok")

            # Dotted commands share a hierarchical registry. Secret mutations
            # return confirmation continuations without exposing values.
            secret_help = protocol.handle_input("/secret")
            assert secret_help.status["ok"] is True
            assert {
                item["name"] for item in secret_help.data["subcommands"]
            } == {"secret.clear", "secret.list", "secret.set"}

            secret_list = protocol.handle_input("/secret.list")
            assert [item["name"] for item in secret_list.data["secrets"]] == [
                "openai_api_key",
                "claude_api_key",
                "brave_search_api_key",
                "openai_admin_api_key",
                "claude_admin_api_key",
            ]
            assert protocol.handle_input("/secret.clear").status["code"] == "INVALID_ARGUMENT"
            assert (
                protocol.handle_input("/secret.clear missing_key").status["code"]
                == "UNKNOWN_SECRET"
            )
            bad_set = protocol.handle_input("/secret.set missing_key must-not-leak")
            assert bad_set.status["code"] == "UNKNOWN_SECRET"
            assert "must-not-leak" not in bad_set.to_json()

            first_value = "claude-first-sensitive"
            first_set = protocol.handle_input(
                f"/secret.set claude_api_key {first_value}"
            )
            assert first_set.directive is None
            assert first_set.data["confirmed"] is False
            assert secret_store.get_secret("aiix", "claude_api_key") == first_value
            assert first_value not in first_set.to_json()

            second_value = "claude-second-sensitive"
            overwrite = protocol.handle_input(
                f"/secret.set claude_api_key {second_value}"
            )
            assert overwrite.directive == "interact"
            assert overwrite.status["code"] == "CONFIRMATION_REQUIRED"
            assert second_value not in overwrite.to_json()
            confirmation = overwrite.data["interaction"]
            assert confirmation["action"] == "secret.set"
            cancelled = protocol.resolve_confirmation(confirmation["id"], False)
            assert cancelled.status["code"] == "CANCELLED"
            assert secret_store.get_secret("aiix", "claude_api_key") == first_value

            overwrite = protocol.handle_input(
                f"/secret.set claude_api_key {second_value}"
            )
            confirmation_id = overwrite.data["interaction"]["id"]
            accepted = protocol.resolve_confirmation(confirmation_id, True)
            assert accepted.status["ok"] is True
            assert accepted.data["confirmed"] is True
            assert secret_store.get_secret("aiix", "claude_api_key") == second_value
            assert second_value not in accepted.to_json()

            clear = protocol.handle_input("/secret.clear claude_api_key")
            assert clear.directive == "interact"
            cleared = protocol.resolve_confirmation(
                clear.data["interaction"]["id"],
                True,
            )
            assert cleared.status["ok"] is True
            assert secret_store.get_secret("aiix", "claude_api_key") is None
            print("dotted secret commands + confirmation contract: ok")

            # 1. Internal command: /help lists commands.
            help_response = protocol.handle_input("/help")
            _assert_sections(help_response)
            assert help_response.kind == "internal_command"
            assert help_response.status["ok"] is True
            assert "/help" in help_response.message["text"]
            assert "/api" not in help_response.message["text"]
            assert all(command.name != "api" for command in protocol.list_commands())
            removed_api = protocol.handle_input("/api should-not-be-accepted")
            assert removed_api.status["code"] == "UNKNOWN_COMMAND"

            # /help answers "what kinds of command exist": one line per first-level
            # name, never a dotted leaf.
            help_text = help_response.message["text"]
            listed = [
                line.strip().split(" ", 1)[0]
                for line in help_text.splitlines()
                if line.startswith("  /")
            ]
            assert "/agent" in listed and "/core" in listed and "/debug" in listed
            assert not [name for name in listed if "." in name], listed
            assert "/agent.dump_context" not in help_text

            # A family expands only when asked, and reaches every depth below it.
            agent_help = protocol.handle_input("/agent --help")
            assert agent_help.status["ok"] is True
            assert agent_help.data["parent"] == "agent"
            agent_names = {item["name"] for item in agent_help.data["commands"]}
            assert agent_names == {"agent.dump_context", "agent.dump_model_context"}
            debug_names = {
                item["name"]
                for item in protocol.handle_input("/debug --help").data["commands"]
            }
            assert "debug.context.dump" in debug_names

            # A family that owns a command of its own expands the same way.
            runtime_names = {
                item["name"]
                for item in protocol.handle_input("/runtime --help").data["commands"]
            }
            assert {"runtime", "runtime.list", "runtime.status"} <= runtime_names

            # A bare family name lists it too, matching /runtime and /temp.
            assert protocol.handle_input("/agent").data["parent"] == "agent"
            # An unknown name stays unknown, with or without the flag.
            assert (
                protocol.handle_input("/nope --help").status["code"]
                == "UNKNOWN_COMMAND"
            )
            print("internal /help: ok")

            # 2. Unknown internal command -> error.
            unknown = protocol.handle_input("/does-not-exist")
            _assert_sections(unknown)
            assert unknown.kind == "error"
            assert unknown.status["code"] == "UNKNOWN_COMMAND"
            print("unknown command: ok")

            # 3. Terminal command runs in the local shell.
            terminal = protocol.handle_input("!echo hello-from-shell")
            _assert_sections(terminal)
            assert terminal.kind == "terminal_command"
            assert terminal.status["ok"] is True
            assert terminal.data["return_code"] == 0
            assert "hello-from-shell" in terminal.data["stdout"]
            print("terminal command: ok")

            # 4. Terminal command failure reports a non-zero exit.
            failing = protocol.handle_input('!python -c "import sys; sys.exit(3)"')
            assert failing.kind == "terminal_command"
            assert failing.status["ok"] is False
            assert failing.data["return_code"] == 3
            print("terminal failure exit code: ok")

            # 5. Internal command directive: /exit asks the frontend to quit.
            exit_response = protocol.handle_input("/exit")
            assert exit_response.directive == "quit"
            print("exit directive: ok")

            # 6. Plain text is dispatched as a conversation (ack, reply streams later).
            conversation = protocol.handle_input("what's up?")
            _assert_sections(conversation)
            assert conversation.kind == "conversation"
            assert conversation.data.get("signature")
            print("conversation dispatch: ok")

            # 7. `//` escape sends a literal message beginning with `/`.
            escaped = protocol.handle_input("//not-a-command")
            assert escaped.kind == "conversation"
            print("escape to literal message: ok")

            # 8. The frontend prepares the full config.json before the backend starts:
            #    the backend's default `core` plus the frontend's `cli`/`secrets`.
            config_path = Path(temp_dir) / "config.json"
            config_data = json.loads(config_path.read_text(encoding="utf-8"))
            assert isinstance(config_data.get("core", {}).get("agent"), dict), (
                "frontend did not write the backend core section"
            )
            frontend_defaults = json.loads(bundled_config_text())
            assert config_data.get("cli") == frontend_defaults["cli"], "cli not injected"
            assert config_data.get("secrets") == frontend_defaults["secrets"], "secrets not injected"
            secrets = config_data["secrets"]
            assert isinstance(secrets, dict), "secrets must be keyed by credential name"
            assert set(secrets) == {
                "openai_api_key",
                "claude_api_key",
                "brave_search_api_key",
                "openai_admin_api_key",
                "claude_admin_api_key",
            }
            assert set(config.secrets) == set(secrets)
            assert all("name" not in settings for settings in secrets.values())

            # /reinit resets an edited config.json to the factory default (core + cli + secrets).
            config_path.write_text('{"core": {"agent": {"model": "EDITED"}}}', encoding="utf-8")
            reinit = protocol.handle_input("/reinit")
            assert reinit.kind == "internal_command" and reinit.status["ok"] is True
            reset_data = json.loads(config_path.read_text(encoding="utf-8"))
            assert reset_data["core"]["agent"].get("model") != "EDITED", "core not reset"
            assert reset_data.get("cli") == frontend_defaults["cli"]
            assert reset_data.get("secrets") == frontend_defaults["secrets"]
            print("split config seed + /reinit reset: ok")

            setup_path = Path(temp_dir) / "setup-config.json"
            setup_path.write_text(
                json.dumps(
                    {
                        "cli": {
                            "develop_mode": True,
                            "setup": {
                                "suppress_tool_output": False,
                                "tool_call_policy": "AUTO",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            setup_config = InterfaceConfig.load(
                workspace=Path(temp_dir),
                config_path=setup_path,
            )
            assert setup_config.develop_mode is True
            assert setup_config.suppress_tool_output is False
            assert setup_config.tool_call_policy == "auto"
            print("nested cli setup config: ok")

            # The selected model's credential name indexes the canonical mapping.
            keyed_path = Path(temp_dir) / "keyed-config.json"
            keyed_path.write_text(
                json.dumps(
                    {
                        "core": {"agent": {"model": "claude-sonnet-4-6"}},
                        "secrets": {
                            "openai_api_key": {"use_credential_store": True},
                            "claude_api_key": {"use_credential_store": False},
                        },
                    }
                ),
                encoding="utf-8",
            )
            keyed_config = InterfaceConfig.load(
                workspace=Path(temp_dir),
                config_path=keyed_path,
            )
            assert keyed_config.credential_name == "claude_api_key"
            assert keyed_config.use_credential_store is False
            print("keyed secrets model lookup: ok")

            client.drain(timeout=10.0)
            print("interface input test passed")
            return 0
        finally:
            app.stop()


if __name__ == "__main__":
    raise SystemExit(main())
