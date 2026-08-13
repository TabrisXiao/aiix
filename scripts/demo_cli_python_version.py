"""Demonstrate one formatted CLI run for inspecting tool-call logging.

This script launches the interactive CLI against the mock backend, sends the
same prompt a user would type, and prints the resulting formatted log plus chat
response. It exists purely for inspection/demo use.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    """Run the CLI demo conversation and print its captured output."""

    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["AIIX_MODEL_BACKEND"] = "mock"
    env["AIIX_MOCK_STREAM_COMMAND"] = "python --version"

    with tempfile.TemporaryDirectory() as temp_dir:
        env["AIIX_HOME"] = temp_dir
        completed = subprocess.run(
            [sys.executable, "-m", "aiix_cli.app", "--log"],
            cwd=repo_root,
            env=env,
            input="what's my python version?\n/exit\n",
            text=True,
            capture_output=True,
            check=False,
        )

    if completed.stdout:
        print(completed.stdout, end="")

    if completed.stderr:
        print("stderr:", file=sys.stderr)
        print(completed.stderr, file=sys.stderr, end="")

    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
