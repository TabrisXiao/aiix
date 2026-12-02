"""The default TUI view: prefixed transcript lines with in-place status entries.

User and assistant messages read as ``you>`` / ``aiix>`` lines, tool and subagent
progress as ``run>`` lines, and shell commands as a ``terminal>`` line followed by
one status line that is rewritten as the call settles. Model calls and memory
filing show as pulsing lines pinned under the transcript.

Other views subclass ``BaseView`` and override only the pieces they restyle.
"""

from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.timer import Timer
from textual.widgets import RichLog, Static

from aiix.orchestration.event_contract import Source, TaskFlowUpdated
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage
from aiix_interface import RenderNotice
from aiix_interface.cost_report import format_cost_report
from aiix_interface.job_recovery import format_job_recovery
from aiix_interface.output_format import format_agent_text
from aiix_tui.transcript import SelectableRichLog, Transcript, prefixed_renderable
from aiix_tui.views.contract import InterfaceView, ViewHost

TERMINAL_PREFIX = "terminal> "
SHELL_JOB_STATUS_STYLE = "bold #FEA62B"
THINKING_STYLE = "bold #8B949E"
THINKING_TEXT = "aiix is thinking ..."
# The indicator breathes rather than blinks: a slow fade in and out reads as
# "still working" without the twitch of a hard on/off blink.
THINKING_PULSE_SECONDS = 1.1
THINKING_DIM_OPACITY = 0.35
# Subagent lessons being filed into memory: a glowing line pinned like the
# thinking indicator, then a green line in the history once filing finishes.
MEMORY_INTEGRATING_TEXT = "learnt some lessons and integrating them into memory..."
MEMORY_INTEGRATING_STYLE = "bold #C084FC"
MEMORY_DONE_TEXT = "Memory integration done."
MEMORY_DONE_STYLE = "bold #3FB950"
MEMORY_PULSE_SECONDS = 0.7
MEMORY_DIM_OPACITY = 0.45
TASK_FLOW_DONE_STYLE = "bold #2E8B57"
TASK_FLOW_RUNNING_STYLE = "bold blink #FEA62B"
TASK_FLOW_PENDING_STYLE = "#7DD3FC"


class BaseView(InterfaceView):
    """The standard output view used by every engine without a view of its own."""

    DEFAULT_CSS = """
    BaseView #transcript {
        height: 1fr;
        padding: 0 1;
        background: $surface;
    }
    BaseView #thinking {
        width: 1fr;
        height: 1;
        padding: 0 1;
        background: $surface;
        display: none;
    }
    BaseView #memory-integration {
        width: 1fr;
        height: 1;
        padding: 0 1;
        background: $surface;
        display: none;
    }
    """

    def __init__(self, host: ViewHost, **kwargs: Any) -> None:
        """Start with an empty transcript and no live work."""

        super().__init__(host, **kwargs)
        self.transcript = Transcript(self._log)
        self._workflow_create_signatures: set[str] = set()
        self._pending_task_flows: dict[str, TaskFlowUpdated] = {}
        self._active_shell_jobs: set[str] = set()
        self._active_subagents: set[str] = set()
        # Every delegated runtime seen this session, finished or not, so a late
        # child inference is never mistaken for the main agent's context.
        self._subagent_runtime_ids: set[str] = set()
        # Subject phrase and starting indent per delegated runtime, so the line
        # written at start can be rewritten in place when the child settles.
        self._subagent_lines: dict[str, tuple[str, int]] = {}
        # Every runtime with a model call in flight, main agent and subagents
        # alike, so the indicator survives a parent that is only waiting.
        self._inferring_runtimes: set[str] = set()
        self._thinking_pulse: Timer | None = None
        self._thinking_dim = False
        self._memory_pulse: Timer | None = None
        self._memory_dim = False
        self._progress_indent = 0

    def compose(self) -> ComposeResult:
        """Lay out the transcript with its pinned indicators underneath."""

        yield SelectableRichLog(id="transcript", wrap=True, markup=False)
        # Pinned under the transcript rather than written into it: the log is
        # append-only, so an entry inside it cannot both stay last and pulse.
        yield Static("", id="thinking")
        yield Static("", id="memory-integration")

    # --- InterfaceView contract ----------------------------------------------

    def render_item(self, item: PortPackage | RenderNotice) -> None:
        """Render one typed backend event or frontend-local notice."""

        if isinstance(item, PortPackage):
            self._on_event(item)
            return
        if item.kind == "input" and isinstance(item.payload, dict):
            role = str(item.payload.get("role") or "user")
            content = str(item.payload.get("content") or "")
            if role == "assistant":
                self._assistant(content)
            else:
                self._user(content)
        elif item.kind == "response" and isinstance(item.payload, dict):
            self._render_interface_response(item.payload)
        elif item.kind == "system":
            self._system(str(item.payload or ""))
        elif item.kind == "closed":
            self._error("backend connection closed")

    def render_user(self, text: str) -> None:
        """Render one user message."""

        self._user(text)

    def render_system(self, text: str) -> None:
        """Render one frontend system line."""

        self._system(text)

    def render_error(self, text: str) -> None:
        """Render one frontend error line."""

        self._error(text)

    def begin_run(self) -> None:
        """Reset progress nesting for a newly submitted run."""

        self._progress_indent = 0

    def end_run(self) -> None:
        """Reset nesting and every indicator that a run end leaves stale."""

        self._progress_indent = 0
        self._subagent_lines.clear()
        # A run can end without a matching "done" phase - cancelled, failed, or
        # stopped mid-call - so the indicator clears on the run boundary too.
        self._inferring_runtimes.clear()
        self._refresh_thinking()
        self._stop_memory_integration()

    def reset(self) -> None:
        """Clear the transcript and live-work state before a session replay."""

        self.transcript.clear()
        self._progress_indent = 0
        self._active_shell_jobs.clear()
        self._active_subagents.clear()
        self._subagent_runtime_ids.clear()
        self._subagent_lines.clear()
        self._inferring_runtimes.clear()
        self._refresh_thinking()

    def clear(self) -> None:
        """Clear the visible transcript."""

        self.transcript.clear()

    def reflow(self) -> None:
        """Reflow every transcript entry for the current terminal width."""

        self.transcript.rerender()

    def activity_status_text(self) -> str:
        """Return pluralized counts for live detached work."""

        parts: list[str] = []
        shell_jobs = len(self._active_shell_jobs)
        if shell_jobs:
            suffix = "" if shell_jobs == 1 else "s"
            parts.append(f"{shell_jobs} shell job{suffix}")
        subagents = len(self._active_subagents)
        if subagents:
            suffix = "" if subagents == 1 else "s"
            parts.append(f"{subagents} subagent{suffix}")
        return ", ".join(parts)

    def conversation_history(self) -> str:
        """Return a thread-safe snapshot of the transcript's plain text."""

        return self.transcript.history()

    # --- Event dispatch --------------------------------------------------------

    def _on_event(self, event: PortPackage) -> None:
        """Route one typed workflow package to history or session chrome."""

        if event.data_type is InterfaceEndpoint.PortDataType.TASK_FLOW_UPDATED:
            if event.session_id and event.session_id != self.host.client.session_id:
                return
            if isinstance(event.payload, TaskFlowUpdated):
                if self._workflow_create_signatures:
                    self._pending_task_flows[event.payload.flow_id] = event.payload
                else:
                    self._render_task_flow(event.payload)
            return
        if event.data_type is InterfaceEndpoint.PortDataType.STREAM_CHUNK:
            self._on_stream_chunk(event)
            return
        if event.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE:
            content = str(getattr(event.payload, "content", "") or "")
            mode = str(getattr(event.payload, "mode", "final"))
            if mode == "interrupted":
                suffix = f": {content}" if content else ""
                self._system(f"run interrupted{suffix}")
            elif mode == "compacted":
                self._system(content)
            elif mode != "yielded" or content:
                self._assistant(content)
            if not self.host.client.has_active_work():
                self.host.end_run()
            return
        if event.data_type is InterfaceEndpoint.PortDataType.AGENT_MESSAGE:
            content = str(getattr(event.payload, "content", "") or "")
            if content:
                if event.source is Source.SUBAGENT:
                    self._progress(f"subagent: {format_agent_text(content)}", style="cyan")
                else:
                    self._assistant(content)
            return
        # A refusal is a handshake with `status="busy"`, not a type of its own.
        if (
            event.data_type is InterfaceEndpoint.PortDataType.ACCEPTED
            and getattr(event.payload, "status", None) == "busy"
        ):
            self._system("the previous message is still running; use /stop to interrupt it")
            return
        if event.data_type is InterfaceEndpoint.PortDataType.ERROR:
            message = str(getattr(event.payload, "message", "Unknown backend error."))
            self._error(message)
            if not self.host.client.has_active_work():
                self.host.end_run()
            return
        serialized = event.to_dict()
        self._on_control_event(
            {
                "type": serialized["data_type"],
                "data": serialized["data"].get("payload", {}),
            }
        )

    def _render_interface_response(self, response: dict[str, Any]) -> None:
        """Render one structured result produced by ``InterfaceProtocol``."""

        if response.get("kind") == "conversation":
            return
        if response.get("directive") == "interact":
            return
        if response.get("kind") == "terminal_command":
            data = response.get("data")
            data = data if isinstance(data, dict) else {}
            stdout = str(data.get("stdout", "") or "")
            stderr = str(data.get("stderr", "") or "")
            if stdout:
                self.transcript.write(Text(stdout.rstrip("\r\n")))
            if stderr:
                self.transcript.write(Text(stderr.rstrip("\r\n"), style="red"))
            self._system(f"[exit {data.get('return_code')}]")
            return

        message = response.get("message")
        message = message if isinstance(message, dict) else {}
        text = str(message.get("text", "") or "")
        if not text:
            return
        if message.get("role") == "error":
            self._error(text)
            status = response.get("status")
            if isinstance(status, dict) and status.get("code") == "SEND_FAILED":
                self.host.end_run()
        else:
            self._system(text)
            data = response.get("data")
            if isinstance(data, dict) and data.get("model"):
                self.host.refresh_status()

    def _on_control_event(self, message: dict[str, Any]) -> None:
        """Route a non-terminal contract event to status or main history."""

        message_type = str(message.get("type", ""))
        data = message.get("data")
        if not isinstance(data, dict):
            data = {}

        if message_type == "signal.run.status":
            self.host.set_run_state(
                self._describe_run_status(str(data.get("status", "")))
            )
            return
        if message_type == "signal.agent.inference":
            runtime_id = str(data.get("runtime_id") or "unknown")
            phase = str(data.get("phase") or "")
            if phase == "start":
                self._inferring_runtimes.add(runtime_id)
                self.host.set_run_state("thinking...")
            elif phase == "done":
                self._inferring_runtimes.discard(runtime_id)
                tokens = data.get("context_tokens")
                if isinstance(tokens, int) and runtime_id not in self._subagent_runtime_ids:
                    window = data.get("context_window")
                    self.host.apply_context_usage(
                        tokens, window if isinstance(window, int) else None
                    )
            self._refresh_thinking()
            return
        if message_type == "signal.memory.integration":
            status = str(data.get("status") or "")
            if status == "started":
                self._start_memory_integration()
            elif status == "completed":
                self._stop_memory_integration()
                self._progress(MEMORY_DONE_TEXT, style=MEMORY_DONE_STYLE)
            elif status == "timed_out":
                self._stop_memory_integration()
                self._system("memory integration is still finishing in the background")
            return
        if message_type == "signal.session.updated":
            self.host.apply_session_update(data)
            return
        if message_type == "info.runtime.catalog":
            runtimes = data.get("runtimes")
            items = runtimes if isinstance(runtimes, (list, tuple)) else ()
            if not items:
                self._runtime_message("no runtimes found")
                return
            self._runtime_message(f"{len(items)} runtime(s):")
            for state in items:
                if isinstance(state, dict):
                    self._runtime_message(self._format_runtime_state(state))
            return
        if message_type == "info.cost.report":
            for line in format_cost_report(data):
                self.transcript.write_prefixed("cost> ", line, prefix_style="bold yellow")
            return
        if message_type == "info.runtime.status":
            state = data.get("runtime")
            if isinstance(state, dict):
                self._runtime_message(self._format_runtime_state(state))
            return
        if message_type == "signal.orchestrator.status":
            self._render_orchestrator_status(data)
            return
        if message_type == "signal.runtime.control":
            action = str(data.get("action") or "control")
            runtime_id = str(data.get("runtime_id") or "runtime")
            status = str(data.get("status") or "unknown")
            accepted = bool(data.get("accepted", True))
            detail = str(data.get("message") or "")
            suffix = f" {detail}" if detail else ""
            outcome = action if accepted else f"{action} rejected"
            self._runtime_message(
                f"{outcome} {runtime_id}: {status}.{suffix}".rstrip()
            )
            return
        if message_type == "signal.runtime.subscription":
            runtime_id = str(data.get("runtime_id") or "all")
            action = "watching" if bool(data.get("enabled")) else "stopped watching"
            self._runtime_message(f"{action} {runtime_id}")
            return
        if message_type == "signal.runtime.updated":
            state = data.get("runtime")
            if isinstance(state, dict):
                self._runtime_message("updated " + self._format_runtime_state(state))
            return
        if message_type == "signal.tool.call_requested":
            self._on_tool_call_requested(data)
            return
        if message_type == "signal.shell_job.started":
            signature = str(data.get("signature") or "unknown")
            self._active_shell_jobs.add(signature)
            self.host.refresh_status()
            self._set_shell_job_started(data, signature)
            return
        if message_type == "signal.shell_job.completed":
            signature = str(data.get("signature") or "unknown")
            self._active_shell_jobs.discard(signature)
            self.host.refresh_status()
            self.transcript.write_prefixed(
                TERMINAL_PREFIX,
                Text(f"Job {signature} is done.", style=SHELL_JOB_STATUS_STYLE),
                prefix_style="bold cyan",
            )
            return
        if message_type == "signal.tool.started":
            label, _ = self._describe_tool(data)
            self.host.set_run_state(f"running {label}...")
            return
        if message_type == "signal.tool.completed":
            self._on_tool_completed(data)
            return
        if message_type == "signal.temp.status":
            total = int(data.get("total_bytes") or 0)
            reclaimable = int(data.get("reclaimable_bytes") or 0)
            reclaimed = int(data.get("reclaimed_bytes") or 0)
            deleted = int(data.get("deleted_artifacts") or 0)
            if reclaimed or deleted:
                self._system(
                    f"temp: deleted {deleted} artifact(s), reclaimed {reclaimed} "
                    f"byte(s); {total} byte(s) remain"
                )
            elif bool(data.get("cleanup_confirmation_required")):
                self._system(
                    f"temp limit reached: {total} byte(s), {reclaimable} safely "
                    "reclaimable; run /temp.cleanup to review deletion"
                )
            return
        if message_type == "signal.shell_jobs.recovery":
            self._system("jobs: " + format_job_recovery(data))
            return
        if message_type == "signal.tool.failed":
            label, _ = self._describe_tool(data)
            error = str(data.get("error") or "failed")
            if label == "shell":
                self._set_shell_status(data, f"Failed: {error}", style="bold red")
                return
            self._progress(f"{label} failed: {error}", style="red")
            if str(data.get("tool_name") or "") == "workflow_create":
                self._finish_workflow_create(data, succeeded=False)
            return
        if message_type == "signal.subagent.started":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            task_name = str(data.get("task_name") or "").strip()
            self._active_subagents.add(runtime_id)
            self._subagent_runtime_ids.add(runtime_id)
            self.host.refresh_status()
            subject = self._describe_subagent(subagent, task_name)
            self._subagent_lines[runtime_id] = (subject, self._progress_indent)
            started_text = f"{subject} is running..."
            self._set_subagent_status(runtime_id, started_text, style="cyan")
            self._progress_indent += 1
            self.host.set_run_state(started_text)
            return
        if message_type == "signal.subagent.completed":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            self._active_subagents.discard(runtime_id)
            self.host.refresh_status()
            self._progress_indent = max(0, self._progress_indent - 1)
            subject = self._settled_subagent_subject(runtime_id, subagent)
            self._set_subagent_status(runtime_id, f"{subject} done.", style="green")
            return
        if message_type == "signal.subagent.yielded":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            summary = str(data.get("summary") or "handed control to parent")
            self._active_subagents.discard(runtime_id)
            self.host.refresh_status()
            self._progress_indent = max(0, self._progress_indent - 1)
            subject = self._settled_subagent_subject(runtime_id, subagent)
            self._set_subagent_status(
                runtime_id, f"{subject} yielded: {summary}", style="#79C0FF"
            )
            return
        if message_type == "signal.subagent.iteration_limit":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            subject = self._settled_subagent_subject(runtime_id, subagent)
            self._active_subagents.discard(runtime_id)
            self.host.refresh_status()
            self._progress_indent = max(0, self._progress_indent - 1)
            stuck = " (looked stuck)" if data.get("looks_stuck") else ""
            self._set_subagent_status(
                runtime_id,
                f"{subject} stopped at iteration limit{stuck}",
                style="#D29922",
            )
            return
        if message_type == "signal.subagent.failed":
            subagent = str(data.get("subagent_area", "subagent"))
            runtime_id = str(data.get("subagent_runtime_id") or "unknown")
            self._active_subagents.discard(runtime_id)
            self.host.refresh_status()
            self._progress_indent = max(0, self._progress_indent - 1)
            subject = self._settled_subagent_subject(runtime_id, subagent)
            self._set_subagent_status(runtime_id, f"{subject} FAILED", style="red")

    def _on_tool_call_requested(self, data: dict[str, Any]) -> None:
        """Show one requested tool call and route any approval it needs."""

        label, detail = self._describe_tool(data)
        tool_name = str(data.get("tool_name") or "")
        if tool_name == "workflow_create":
            signature = str(data.get("signature") or "").strip()
            if signature:
                self._workflow_create_signatures.add(signature)
        if tool_name == "workflow_complete_node":
            self.host.set_run_state("updating workflow...")
            return
        if tool_name == "start_subagent":
            # The tool acknowledgement means only that delegation was admitted.
            # The child lifecycle signal has the area and task name and is the
            # one useful line to show in the transcript.
            self.host.set_run_state("starting subagent...")
            return
        description = f"{label}: {detail}".rstrip(": ")
        requires_confirmation = bool(data.get("requires_confirmation"))
        if label == "shell":
            self.transcript.write_prefixed(
                TERMINAL_PREFIX,
                detail,
                prefix_style="bold cyan",
            )
            self._set_shell_status(
                data,
                "Waiting for approval ..." if requires_confirmation else "Running ...",
                style="bold yellow" if requires_confirmation else "bold bright_cyan",
            )
        else:
            state = (
                "waiting for approval"
                if requires_confirmation
                else "checking"
                if tool_name == "shell_job_status"
                else "waiting"
                if tool_name == "shell_job_wait"
                else "running"
            )
            self._progress(
                f"{description} ({state})",
                style="yellow" if requires_confirmation else "cyan",
            )
        if requires_confirmation:
            self.host.request_tool_confirmation(
                data, label=label, description=description
            )
        else:
            self.host.set_run_state(f"running {label}...")

    def _on_tool_completed(self, data: dict[str, Any]) -> None:
        """Settle one tool call's visible line."""

        label, _ = self._describe_tool(data)
        tool_name = str(data.get("tool_name") or "")
        if tool_name in {"start_subagent", "workflow_complete_node"}:
            return
        if label == "shell":
            self._set_shell_status(data, "Success", style="bold green")
            return
        if tool_name in {"shell_job_status", "shell_job_wait"}:
            result_status = str(data.get("result_status") or "unknown")
            style = (
                "green"
                if result_status == "succeeded"
                else "red"
                if result_status in {"failed", "cancelled", "lost"}
                else "cyan"
            )
            self._progress(f"{label}: {result_status}", style=style)
            return
        if tool_name == "workflow_create":
            self._finish_workflow_create(data, succeeded=True)
            return
        return_code = data.get("return_code")
        suffix = f" (exit {return_code})" if return_code is not None else ""
        self._progress(f"{label} finished{suffix}", style="green")

    def _on_stream_chunk(self, event: PortPackage) -> None:
        """Render one typed tool stdout/stderr chunk in the main history."""

        channel = str(getattr(event.payload, "channel", "stdout"))
        text = str(getattr(event.payload, "content", ""))
        for line in text.splitlines():
            if line:
                self._progress(f"{channel}: {line}", style="dim")

    # --- Task flows ------------------------------------------------------------

    @staticmethod
    def _task_flow_text(flow: TaskFlowUpdated) -> Text:
        """Format one complete workflow snapshot for the main transcript."""

        status_presentation = {
            "succeeded": ("Done", TASK_FLOW_DONE_STYLE),
            "skipped": ("Done", TASK_FLOW_DONE_STYLE),
            "running": ("Running...", TASK_FLOW_RUNNING_STYLE),
            "awaiting_review": ("Running...", TASK_FLOW_RUNNING_STYLE),
            "pending": ("Pending", TASK_FLOW_PENDING_STYLE),
            "failed": ("Failed", "bold red"),
            "blocked": ("Blocked", "bold red"),
            "interrupted": ("Paused", "bold yellow"),
            "cancelled": ("Cancelled", "dim"),
        }
        text = Text()
        text.append(f"{flow.name} flow:\n", style="bold white")
        for index, node in enumerate(flow.nodes):
            label, style = status_presentation.get(
                node.status, (node.status.title() or "Unknown", "dim")
            )
            text.append(f"  {label:<12}", style=style)
            text.append(node.name, style="white")
            if index < len(flow.nodes) - 1:
                text.append("\n")
        return text

    def _render_task_flow(self, flow: TaskFlowUpdated) -> None:
        """Append or replace one task flow inside the normal transcript."""

        entry_id = f"task-flow:{flow.flow_id}"
        text = self._task_flow_text(flow)
        if not self.transcript.replace(entry_id, text, renderable=text):
            self.transcript.write(text, entry_id=entry_id, pinned=True)

    def _finish_workflow_create(
        self,
        data: dict[str, Any],
        *,
        succeeded: bool,
    ) -> None:
        """Render the created identity and release its buffered task-flow snapshot."""

        signature = str(data.get("signature") or "").strip()
        if signature:
            self._workflow_create_signatures.discard(signature)
        if self._workflow_create_signatures:
            return
        snapshots = tuple(self._pending_task_flows.values())
        self._pending_task_flows.clear()
        if succeeded:
            for snapshot in snapshots:
                self._progress(
                    f"created workflow: {snapshot.name}  {snapshot.flow_id}",
                    style="green",
                )
                self._render_task_flow(snapshot)

    # --- Runtime control output ------------------------------------------------

    def _runtime_message(self, text: str) -> None:
        """Render runtime control output with the shared aligned transcript writer."""

        self.transcript.write_prefixed(
            "runtime> ",
            text,
            prefix_style="bold magenta",
        )

    def _render_orchestrator_status(self, data: dict[str, Any]) -> None:
        """Render the orchestrator status summary as runtime transcript lines."""

        status = str(data.get("status") or "unknown")
        workspace = str(data.get("workspace") or "")
        self._runtime_message(
            f"orchestrator {status}"
            + (f" (workspace {workspace})" if workspace else " (no workspace)")
        )
        runtimes = data.get("runtimes")
        items = runtimes if isinstance(runtimes, (list, tuple)) else ()
        self._runtime_message(f"{len(items)} runtime(s):")
        for state in items:
            if isinstance(state, dict):
                self._runtime_message(self._format_runtime_state(state))
        modules = data.get("modules")
        for module in modules if isinstance(modules, (list, tuple)) else ():
            if not isinstance(module, dict):
                continue
            message = str(module.get("message") or "")
            self._runtime_message(
                f"module {module.get('module_id') or 'module'} "
                f"{module.get('status') or 'unknown'}"
                + (f": {message}" if message else "")
            )
        scheduler = data.get("scheduler")
        if isinstance(scheduler, dict):
            self._runtime_message(
                f"scheduler {int(scheduler.get('active_runtimes') or 0)} runtime lease(s), "
                f"{int(scheduler.get('active_operations') or 0)} operation lease(s), "
                f"{int(scheduler.get('active_shell_jobs') or 0)} shell job lease(s), "
                f"{int(scheduler.get('waiting_admissions') or 0)} waiting"
            )
        errors = data.get("retention_errors")
        for error in errors if isinstance(errors, (list, tuple)) else ():
            self._runtime_message(f"retention error: {error}")

    @staticmethod
    def _format_runtime_state(state: dict[str, Any]) -> str:
        """Render one serialized runtime state as a compact stable line."""

        runtime_id = str(state.get("runtime_id") or "runtime")
        runtime_kind = str(state.get("runtime_kind") or "unknown")
        status = str(state.get("status") or "unknown")
        operations = int(state.get("active_operations") or 0)
        parent = state.get("parent_runtime_id")
        parent_text = f" parent={parent}" if parent else ""
        return (
            f"{runtime_id} [{runtime_kind}] {status} ops={operations}"
            f"{parent_text}"
        )

    # --- Phrasing ----------------------------------------------------------------

    @staticmethod
    def _describe_run_status(status: str) -> str:
        """Turn a run status value into a status-line phrase."""

        phrases = {
            "running": "working...",
            "waiting": "waiting...",
            "waiting_instruction": "waiting for input...",
            "compacting": "compacting context...",
            "completed": "ready",
            "interrupted": "interrupted",
            "failed": "run failed",
        }
        return phrases.get(status, status or "working...")

    @staticmethod
    def _describe_tool(data: dict[str, Any]) -> tuple[str, str]:
        """Return a short label and detail string for one tool call."""

        name = str(data.get("tool_name", "tool"))
        if name == "shell_command":
            label = "shell"
        elif name.startswith("shell_job_"):
            label = f'shell job "{name.removeprefix("shell_job_").replace("_", " ")}"'
        else:
            label = name.replace("_", " ")
        arguments = data.get("arguments")
        detail = ""
        if isinstance(arguments, dict):
            if name == "workflow_create":
                title = arguments.get("title")
                detail = title if isinstance(title, str) else ""
            else:
                command = arguments.get("command")
                if isinstance(command, str):
                    detail = command
                else:
                    detail = ", ".join(
                        f"{key}={value}" for key, value in arguments.items()
                    )
        return label, detail

    @staticmethod
    def _describe_subagent(area: str, task_name: str) -> str:
        """Name one delegation the way a reader would say it aloud.

        Both halves arrive as identifiers - `internet_research`, `check_the_date`
        - so the underscores come out to leave "Subagent of internet research for
        check the date". Either half can be missing, and the phrase still has to
        read. The result is a subject, not a sentence: the lifecycle handlers
        finish it with "is running..." or "done.".
        """

        readable_area = area.replace("_", " ").strip()
        readable_task = task_name.replace("_", " ").strip()
        subject = f"Subagent of {readable_area}" if readable_area else "Subagent"
        return f"{subject} for {readable_task}" if readable_task else subject

    def _settled_subagent_subject(self, runtime_id: str, area: str) -> str:
        """Return the subject phrase for a delegation that has just settled.

        Only the start signal carries the task name, so the phrase is recalled
        rather than rebuilt. A session restored while a child was already running
        has no memory of it, and falls back to naming the area alone.
        """

        remembered, _ = self._subagent_lines.get(runtime_id, ("", 0))
        return remembered or self._describe_subagent(area, "")

    # --- Transcript entries ------------------------------------------------------

    def _user(self, text: str) -> None:
        """Render one user message."""

        self.transcript.write_prefixed("you> ", text, prefix_style="bold cyan")

    def _assistant(self, text: str) -> None:
        """Render one assistant message.

        The history copy keeps the model's original text; only the drawn
        renderable goes through the output formatting layer.
        """

        content = Text.assemble(Text("aiix> "), Text(text))
        body = Text(format_agent_text(text))
        renderable = prefixed_renderable("aiix> ", body, "bold green")
        self.transcript.write(content, renderable=renderable)

    def _system(self, text: str) -> None:
        """Render one subdued system line."""

        self.transcript.write_prefixed(
            "sys> ",
            Text(text, style="dim"),
            prefix_style="dim",
        )

    def _error(self, text: str) -> None:
        """Render one error line."""

        self.transcript.write_prefixed(
            "error: ",
            Text(text, style="bold red"),
            prefix_style="bold red",
        )

    def _progress(
        self,
        text: str,
        style: str = "",
        *,
        entry_id: str | None = None,
        indent: int | None = None,
    ) -> None:
        """Append compact tool/subagent progress to the main history."""

        prefix = "  " * (self._progress_indent if indent is None else indent)
        self.transcript.write_prefixed(
            "run> ",
            Text(prefix + text, style=style),
            prefix_style="dim cyan",
            entry_id=entry_id,
        )

    def _set_subagent_status(
        self,
        runtime_id: str,
        text: str,
        *,
        style: str,
    ) -> None:
        """Create or replace the single visible status line for one subagent.

        The line is written once when the child starts and rewritten in place
        when it settles, so one delegation reads as one entry that changes state
        rather than a pair of lines the reader has to match up. The indent is the
        one in force when the child started, since by the time it finishes the
        nesting has already unwound.
        """

        _, indent = self._subagent_lines.get(runtime_id, ("", self._progress_indent))
        body = Text("  " * indent + text, style=style)
        content = Text.assemble(Text("run> "), body)
        renderable = prefixed_renderable("run> ", body, "dim cyan")
        self.transcript.upsert(
            f"subagent-status:{runtime_id}", content, renderable=renderable
        )

    @staticmethod
    def _tool_status_entry_id(data: dict[str, Any]) -> str | None:
        """Return the stable transcript entry ID for one tool lifecycle."""

        signature = str(data.get("signature") or "").strip()
        return f"tool-status:{signature}" if signature else None

    def _set_shell_status(
        self,
        data: dict[str, Any],
        text: str,
        *,
        style: str,
    ) -> None:
        """Create or replace the single visible status line for a shell call."""

        prefix = " " * len(TERMINAL_PREFIX)
        body = Text(text, style=style)
        self.transcript.upsert(
            self._tool_status_entry_id(data),
            Text.assemble(prefix, body),
            renderable=prefixed_renderable(prefix, body),
        )

    def _set_shell_job_started(
        self,
        data: dict[str, Any],
        signature: str,
    ) -> None:
        """Replace transient shell progress with the durable job identity."""

        body = Text(f"Started the job {signature}", style=SHELL_JOB_STATUS_STYLE)
        self.transcript.upsert(
            self._tool_status_entry_id(data),
            Text.assemble(Text(TERMINAL_PREFIX), body),
            renderable=prefixed_renderable(TERMINAL_PREFIX, body, "bold cyan"),
        )

    # --- Pinned indicators -------------------------------------------------------

    def _refresh_thinking(self) -> None:
        """Show or hide the indicator to match the runtimes currently inferring."""

        if self._inferring_runtimes:
            self._start_thinking()
        else:
            self._stop_thinking()

    def _start_thinking(self) -> None:
        """Pin the pulsing indicator under the transcript."""

        indicator = self.query_one("#thinking", Static)
        if self._thinking_pulse is not None:
            return
        indicator.update(Text(THINKING_TEXT, style=THINKING_STYLE))
        indicator.display = True
        self._thinking_dim = False
        self._thinking_pulse = self.set_interval(
            THINKING_PULSE_SECONDS, self._pulse_thinking
        )
        self._pulse_thinking()

    def _pulse_thinking(self) -> None:
        """Fade the indicator toward the other end of its range."""

        self._thinking_dim = not self._thinking_dim
        self.query_one("#thinking", Static).styles.animate(
            "text_opacity",
            value=THINKING_DIM_OPACITY if self._thinking_dim else 1.0,
            duration=THINKING_PULSE_SECONDS,
        )

    def _stop_thinking(self) -> None:
        """Hide the indicator and leave no animation running behind it."""

        if self._thinking_pulse is not None:
            self._thinking_pulse.stop()
            self._thinking_pulse = None
        indicator = self.query_one("#thinking", Static)
        indicator.styles.text_opacity = 1.0
        indicator.display = False

    def _start_memory_integration(self) -> None:
        """Pin the glowing memory-integration line under the transcript."""

        indicator = self.query_one("#memory-integration", Static)
        indicator.update(Text(MEMORY_INTEGRATING_TEXT, style=MEMORY_INTEGRATING_STYLE))
        indicator.display = True
        if self._memory_pulse is not None:
            return
        self._memory_dim = False
        self._memory_pulse = self.set_interval(
            MEMORY_PULSE_SECONDS, self._pulse_memory_integration
        )
        self._pulse_memory_integration()

    def _pulse_memory_integration(self) -> None:
        """Glow: fade the line toward the other end of its range."""

        self._memory_dim = not self._memory_dim
        self.query_one("#memory-integration", Static).styles.animate(
            "text_opacity",
            value=MEMORY_DIM_OPACITY if self._memory_dim else 1.0,
            duration=MEMORY_PULSE_SECONDS,
        )

    def _stop_memory_integration(self) -> None:
        """Hide the glowing line and leave no animation running behind it."""

        if self._memory_pulse is not None:
            self._memory_pulse.stop()
            self._memory_pulse = None
        indicator = self.query_one("#memory-integration", Static)
        indicator.styles.text_opacity = 1.0
        indicator.display = False

    def _log(self) -> RichLog:
        """Return the transcript widget."""

        return self.query_one("#transcript", RichLog)


__all__ = [
    "BaseView",
    "MEMORY_DONE_STYLE",
    "MEMORY_DONE_TEXT",
    "MEMORY_INTEGRATING_STYLE",
    "MEMORY_INTEGRATING_TEXT",
    "SHELL_JOB_STATUS_STYLE",
    "TASK_FLOW_DONE_STYLE",
    "TASK_FLOW_PENDING_STYLE",
    "TASK_FLOW_RUNNING_STYLE",
    "TERMINAL_PREFIX",
    "THINKING_STYLE",
    "THINKING_TEXT",
]
