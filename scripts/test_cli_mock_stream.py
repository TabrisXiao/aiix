"""Test that the CLI prints streamed tool output from the mock backend."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    """Run the CLI against the mock backend and assert stream output is visible."""

    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["AIIX_MODEL_BACKEND"] = "mock"
    env["AIIX_MOCK_STREAM_COMMAND"] = "echo mock stdout && echo mock stderr 1>&2 && echo mock done"

    with tempfile.TemporaryDirectory() as temp_dir:
        env["AIIX_DATA_ROOT"] = temp_dir
        completed = subprocess.run(
            [sys.executable, "aiix.cli", "--log"],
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
        "[backend_to_ui] agent inference: start --> done",
        "[backend_to_ui] agent call function: shell",
        "stdout: mock stdout",
        "stdout: mock done",
        "stderr: mock stderr",
        "[backend_to_ui] function: shell done",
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

    print("cli mock stream test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
