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
            [sys.executable, "aiix.cli", "--log"],
            cwd=repo_root,
            env=env,
            input="run mock stream tool\n/exit\n",
            text=True,
            capture_output=True,
            check=False,
        )
        plain_completed = subprocess.run(
            [sys.executable, "aiix.cli"],
            cwd=repo_root,
            env=env,
            input="run mock stream tool\n/exit\n",
            text=True,
            capture_output=True,
            check=False,
        )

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
    plain_required = [
        "sys> shell command running.",
        "sys> shell command finished.",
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
