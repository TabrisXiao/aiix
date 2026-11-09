"""Test CLI tool lifecycle output with raw tool streams suppressed by default.

Enables `core.stream_activity` so the orchestrator echoes each inbound request onto
the output plane. One run checks the CLI trace and a second normal-mode run checks
the concise running/finished lifecycle notices.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    """Assert lifecycle visibility and default tool-stream suppression."""

    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["AIIX_MODEL_BACKEND"] = "mock"
    env["AIIX_MOCK_STREAM_COMMAND"] = "echo mock stdout && echo mock stderr 1>&2 && echo mock done"

    with tempfile.TemporaryDirectory() as temp_dir:
        env["AIIX_HOME"] = temp_dir
        # Turn on the orchestrator's input echo so the CLI gets the tracing stream.
        # A partial config is enough: the backend layers its `core` defaults under it.
        (Path(temp_dir) / "config.json").write_text(
            json.dumps({"core": {"stream_activity": True}}), encoding="utf-8"
        )
        completed = subprocess.run(
            [sys.executable, "-m", "aiix_cli.app", "--log"],
            cwd=repo_root,
            env=env,
            input="run mock stream tool\n/exit\n",
            text=True,
            capture_output=True,
            check=False,
        )
        plain_completed = subprocess.run(
            [sys.executable, "-m", "aiix_cli.app"],
            cwd=repo_root,
            env=env,
            input="run mock stream tool\n/exit\n",
            text=True,
            capture_output=True,
            check=False,
        )
        debug_bundle = Path(temp_dir) / "cli debug bundle"
        debug_completed = subprocess.run(
            [sys.executable, "-m", "aiix_cli.app"],
            cwd=repo_root,
            env=env,
            input=f'/debug.dump "{debug_bundle}"\n/exit\n',
            text=True,
            capture_output=True,
            check=False,
        )
        debug_session_files = list(debug_bundle.glob("session.json"))
        debug_has_config = (debug_bundle / "config.json").is_file()
        debug_chat = (
            (debug_bundle / "chat.txt").read_text(encoding="utf-8")
            if (debug_bundle / "chat.txt").is_file()
            else ""
        )
        effective_shell_arguments = None
        conversation_statuses: list[dict[str, object]] = []
        for session_path in (Path(temp_dir) / "sessions").glob("*/session.json"):
            session_payload = json.loads(session_path.read_text(encoding="utf-8"))
            for agent in session_payload.get("agents", {}).values():
                status = agent.get("metadata", {}).get("conversation_status")
                if isinstance(status, dict):
                    conversation_statuses.append(status)
                for message in agent.get("messages", []):
                    for tool_call in message.get("tool_calls", []):
                        arguments = tool_call.get("arguments", {})
                        if (
                            tool_call.get("name") == "shell_command"
                            and "mock stdout" in str(arguments.get("command", ""))
                        ):
                            effective_shell_arguments = arguments

    if completed.returncode != 0:
        raise RuntimeError(
            "CLI stream test failed.\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

    required_fragments = [
        # A request couples with its handshake; other signals stand on their own line.
        "[trace] run.message --> accepted",
        "[trace] agent.inference(start)",
        "[trace] tool.call_requested(shell_command)",
        "[trace] tool.started(shell_command)",
        "[trace] tool.completed(shell_command)",
        "[trace] run.response",
        "aiix> Mock stream tool finished.",
    ]
    missing = [fragment for fragment in required_fragments if fragment not in completed.stdout]
    if missing:
        raise RuntimeError(
            "CLI stream output did not contain all expected fragments.\n"
            f"Missing: {missing}\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

    suppressed_fragments = [
        "stdout: mock stdout",
        "stdout: mock done",
        "stderr: mock stderr",
    ]
    leaked = [fragment for fragment in suppressed_fragments if fragment in completed.stdout]
    if leaked:
        raise RuntimeError(
            "CLI rendered tool output despite suppress_tool_output=true.\n"
            f"Unexpected: {leaked}\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

    if plain_completed.returncode != 0:
        raise RuntimeError(
            "Normal CLI lifecycle test failed.\n"
            f"stdout:\n{plain_completed.stdout}\n"
            f"stderr:\n{plain_completed.stderr}"
        )
    if debug_completed.returncode != 0:
        raise RuntimeError(
            "CLI debug-bundle test failed.\n"
            f"stdout:\n{debug_completed.stdout}\n"
            f"stderr:\n{debug_completed.stderr}"
        )
    if not debug_has_config or len(debug_session_files) != 1:
        raise RuntimeError("CLI debug bundle is missing config or session JSON.")
    if "you> /debug.dump" not in debug_chat:
        raise RuntimeError(f"CLI debug bundle is missing chat history:\n{debug_chat}")
    plain_required = [
        "aiix> I will run the mock shell tool now.",
        "terminal> echo mock stdout && echo mock stderr 1>&2 && echo mock done",
        "terminal> Success",
        "aiix> Mock stream tool finished.",
    ]
    plain_missing = [
        fragment for fragment in plain_required if fragment not in plain_completed.stdout
    ]
    if plain_missing:
        raise RuntimeError(
            "Normal CLI did not show all tool lifecycle notices.\n"
            f"Missing: {plain_missing}\n"
            f"stdout:\n{plain_completed.stdout}\n"
            f"stderr:\n{plain_completed.stderr}"
        )
    if plain_completed.stdout.index(
        "aiix> I will run the mock shell tool now."
    ) > plain_completed.stdout.index("terminal> echo mock stdout"):
        raise RuntimeError("Assistant pre-tool content was printed after tool execution began.")
    if not isinstance(effective_shell_arguments, dict):
        raise RuntimeError("Persisted shell tool request was not found.")
    if effective_shell_arguments.get("mode") != "foreground":
        raise RuntimeError("Persisted shell tool request is missing effective mode.")
    if not effective_shell_arguments.get("working_directory"):
        raise RuntimeError("Persisted shell tool request is missing effective working directory.")
    if not conversation_statuses:
        raise RuntimeError("Persisted conversation status was not found.")
    expected_status_fields = {
        "provider",
        "model",
        "total_model_calls",
        "total_input_tokens",
        "total_cached_input_tokens",
        "total_output_tokens",
        "total_tokens",
        "total_estimated_cost_usd",
        "last_round_tokens",
        "last_round_estimated_cost_usd",
        "context_tokens",
        "context_window_tokens",
        "last_turn_status",
        "updated_at",
    }
    removed_status_fields = {
        "estimated_cost_usd",
        "last_turn_signature",
        "last_turn_model_calls",
        "last_turn_tool_calls",
        "last_turn_input_tokens",
        "last_turn_cached_input_tokens",
        "last_turn_output_tokens",
        "last_turn_total_tokens",
        "last_turn_tokens",
        "last_turn_estimated_cost_usd",
    }
    for status in conversation_statuses:
        if set(status) != expected_status_fields:
            raise RuntimeError(f"Unexpected conversation status shape: {status}")
        if removed_status_fields & set(status):
            raise RuntimeError(f"Redundant last-turn status fields persisted: {status}")
    plain_leaked = [
        fragment for fragment in suppressed_fragments if fragment in plain_completed.stdout
    ]
    if plain_leaked:
        raise RuntimeError(
            "Normal CLI rendered suppressed tool output.\n"
            f"Unexpected: {plain_leaked}\n"
            f"stdout:\n{plain_completed.stdout}\n"
            f"stderr:\n{plain_completed.stderr}"
        )

    print("cli mock stream test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
