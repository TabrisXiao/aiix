"""Verify frontend runtime controls, correlation, authorization, and watching."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from io import StringIO
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix.orchestration.event_contract import (  # noqa: E402
    OrchestratorStatus,
    RuntimeCatalog,
    ShellJobCompleted,
    ShellJobStarted,
    Source,
    ToolCallRequested,
    ToolCompleted,
    build_workflow_package,
)
from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix_interface import InterfaceConfig  # noqa: E402
from aiix_cli.renderer import CliRenderer  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def _events_for(app: InProcApp, signature: str):
    with app._lock:  # noqa: SLF001 - test harness snapshot
        return [event for event in app.events if event.signature == signature]


def _wait_request(
    app: InProcApp,
    signature: str,
    data_type: InterfaceEndpoint.PortDataType,
) -> bool:
    return app.wait_for(
        lambda package: package.signature == signature
        and package.data_type is data_type
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("ANTHROPIC_API_KEY", None)
        app = InProcApp(InterfaceConfig.load())
        session_id = app.start()
        job_signature: str | None = None
        try:
            session = app.context.session_service.get_session(session_id)

            listed = app.protocol.handle_input("/runtime.list")
            assert listed.status["code"] == "RUNTIME_REQUESTED"
            list_request = str(listed.data["signature"])
            assert _wait_request(app, list_request, InterfaceEndpoint.PortDataType.RUNTIME_CATALOG)
            list_replies = _events_for(app, list_request)
            assert [event.data_type for event in list_replies] == [
                InterfaceEndpoint.PortDataType.ACCEPTED,
                InterfaceEndpoint.PortDataType.RUNTIME_CATALOG,
            ]
            catalog = list_replies[-1].payload
            assert isinstance(catalog, RuntimeCatalog)
            runtime_ids = {state.runtime_id for state in catalog.runtimes}
            # A session catalogs the runtimes it scopes: agents. The tool runtime
            # belongs to the orchestrator and to no session (`D7`).
            assert session.main_runtime_id in runtime_ids
            serialized = list_replies[-1].to_dict()["data"]["payload"]["runtimes"]
            assert isinstance(serialized[0], dict)
            cli_output = StringIO()
            cli_renderer = CliRenderer(output_stream=cli_output, simple=True)
            cli_renderer.set_interactive(True)
            cli_renderer.render_item(list_replies[-1])
            # One: the session's agent. The tool runtime belongs to the
            # orchestrator and is scoped by no session (`D7`).
            assert "runtime> 1 runtime(s):" in cli_output.getvalue()
            assert "[agent] idle" in cli_output.getvalue()

            # The orchestrator summary covers what no session catalogs: the shared
            # runtimes. It needs no session and rolls everything up into one status.
            summarized = app.protocol.handle_input("/orchestrator.status")
            assert summarized.status["code"] == "ORCHESTRATOR_STATUS_REQUESTED"
            summary_request = str(summarized.data["signature"])
            assert _wait_request(
                app, summary_request, InterfaceEndpoint.PortDataType.ORCHESTRATOR_STATUS
            )
            summary_replies = _events_for(app, summary_request)
            assert [event.data_type for event in summary_replies] == [
                InterfaceEndpoint.PortDataType.ACCEPTED,
                InterfaceEndpoint.PortDataType.ORCHESTRATOR_STATUS,
            ]
            summary = summary_replies[-1].payload
            assert isinstance(summary, OrchestratorStatus)
            assert summary.status == "idle", summary
            assert summary.workspace
            summarized_ids = {state.runtime_id for state in summary.runtimes}
            assert session.main_runtime_id in summarized_ids
            assert app.orchestrator.tool_runtime_id in summarized_ids
            assert all(
                state.status in {"idle", "active", "error", "lost", "terminated", "finished"}
                for state in summary.runtimes
            )
            summary_output = StringIO()
            summary_renderer = CliRenderer(output_stream=summary_output, simple=True)
            summary_renderer.set_interactive(True)
            summary_renderer.render_item(summary_replies[-1])
            assert "orchestrator> idle (workspace " in summary_output.getvalue()
            assert "[shell_execution] idle" in summary_output.getvalue()
            assert "scheduler> " in summary_output.getvalue()

            shell_output = StringIO()
            shell_renderer = CliRenderer(output_stream=shell_output, simple=True)
            shell_renderer.set_interactive(True)
            lifecycle = (
                build_workflow_package(
                    InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED,
                    ToolCallRequested(
                        signature="sig_foreground",
                        tool_name="shell_command",
                        arguments={"command": "echo foreground", "mode": "foreground"},
                    ),
                    source=Source.AGENT_RUNTIME,
                    final=False,
                ),
                build_workflow_package(
                    InterfaceEndpoint.PortDataType.TOOL_COMPLETED,
                    ToolCompleted(
                        signature="sig_foreground",
                        tool_name="shell_command",
                    ),
                    source=Source.AGENT_RUNTIME,
                    final=False,
                ),
                build_workflow_package(
                    InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED,
                    ToolCallRequested(
                        signature="sig_job_cli",
                        tool_name="shell_command",
                        arguments={"command": "echo detached", "mode": "job"},
                    ),
                    source=Source.AGENT_RUNTIME,
                    final=False,
                ),
                build_workflow_package(
                    InterfaceEndpoint.PortDataType.SHELL_JOB_STARTED,
                    ShellJobStarted(signature="sig_job_cli"),
                    source=Source.AGENT_RUNTIME,
                    final=False,
                ),
                build_workflow_package(
                    InterfaceEndpoint.PortDataType.SHELL_JOB_COMPLETED,
                    ShellJobCompleted(signature="sig_job_cli", status="succeeded"),
                    source=Source.ORCHESTRATOR,
                    final=False,
                ),
            )
            for package in lifecycle:
                shell_renderer.render_item(package)
            rendered_shell = shell_output.getvalue()
            assert "terminal> echo foreground" in rendered_shell
            assert rendered_shell.count("terminal> Success") == 1
            assert "terminal> echo detached" in rendered_shell
            assert "terminal> Started the job sig_job_cli" in rendered_shell
            assert "terminal> Job sig_job_cli is done." in rendered_shell

            status = app.protocol.handle_input(
                f"/runtime.status {session.main_runtime_id}"
            )
            status_request = str(status.data["signature"])
            assert _wait_request(app, status_request, InterfaceEndpoint.PortDataType.RUNTIME_STATUS)
            status_replies = _events_for(app, status_request)
            assert [event.data_type for event in status_replies] == [
                InterfaceEndpoint.PortDataType.ACCEPTED,
                InterfaceEndpoint.PortDataType.RUNTIME_STATUS,
            ]
            state = status_replies[-1].payload.runtime
            assert state.runtime_id == session.main_runtime_id
            assert state.runtime_kind == "agent"
            assert state.session_id == session_id

            foreign = app.context.session_service.create_session("foreign runtime")
            app.orchestrator._ensure_session_runtimes(foreign.session_id)  # noqa: SLF001
            denied = app.protocol.handle_input(
                f"/runtime.status {foreign.main_runtime_id}"
            )
            denied_request = str(denied.data["signature"])
            assert _wait_request(app, denied_request, InterfaceEndpoint.PortDataType.ERROR)
            denied_replies = _events_for(app, denied_request)
            assert [event.data_type for event in denied_replies] == [InterfaceEndpoint.PortDataType.ERROR]
            assert "Cross-session" in str(denied_replies[0].payload.message)

            # Admission never depends on busyness: an idle runtime accepts into its
            # runtime-level inbox. Because no worker exists to apply it, the runtime
            # must wake itself and drain, rather than stranding the instruction.
            instruction = app.protocol.handle_input(
                f"/runtime.instruction {session.main_runtime_id} keep going"
            )
            instruction_request = str(instruction.data["signature"])
            assert _wait_request(app, instruction_request, InterfaceEndpoint.PortDataType.RUNTIME_CONTROL)
            instruction_replies = _events_for(app, instruction_request)
            # Only the opening pair is deterministic. The wake this test goes on to
            # require (below) emits a second RUNTIME_CONTROL carrying `applied`, and
            # whether it lands before this snapshot is a race with the drain. Assert
            # the prefix and the queued handshake; the drain is asserted on its own.
            assert [event.data_type for event in instruction_replies[:2]] == [
                InterfaceEndpoint.PortDataType.ACCEPTED,
                InterfaceEndpoint.PortDataType.RUNTIME_CONTROL,
            ]
            assert instruction_replies[1].payload.status == "queued"
            assert all(
                event.data_type is InterfaceEndpoint.PortDataType.RUNTIME_CONTROL
                for event in instruction_replies[2:]
            )

            def _instruction_drained() -> bool:
                return any(
                    "keep going" in message.content
                    for message in app.context.session_service.list_messages(
                        session_id, session.main_runtime_id
                    )
                )

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not _instruction_drained():
                time.sleep(0.05)
            assert _instruction_drained(), "idle runtime never drained its inbox"

            watch = app.protocol.handle_input("/runtime.watch all")
            watch_request = str(watch.data["signature"])
            assert _wait_request(app, watch_request, InterfaceEndpoint.PortDataType.RUNTIME_SUBSCRIPTION)

            command = (
                f'"{sys.executable}" -c "import time; '
                "print('FRONTEND_JOB', flush=True); time.sleep(30)\""
            )
            started = app.client.call_tool(
                "shell_command",
                {"command": command, "mode": "job"},
            )
            job_signature = str(started["result"]["output"]["signature"])
            assert app.context.runtime_registry.get(job_signature) is None
            cancelled = app.context.shell_execution.cancel(
                job_signature,
                session_id=app.client.session_id,
            )
            assert cancelled == {
                "signature": job_signature,
                "content": "terminated",
            }

            unwatch = app.protocol.handle_input("/runtime.unwatch all")
            unwatch_request = str(unwatch.data["signature"])
            assert _wait_request(
                app,
                unwatch_request,
                InterfaceEndpoint.PortDataType.RUNTIME_SUBSCRIPTION,
            )
            print("frontend runtime subscriptions exclude managed shell jobs")
        finally:
            if job_signature is not None:
                try:
                    app.context.shell_execution.cancel(
                        job_signature,
                        session_id=app.client.session_id,
                    )
                except Exception:  # noqa: BLE001
                    pass
            app.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
