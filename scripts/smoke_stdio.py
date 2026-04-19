"""Run a simple stdio smoke test against the aiix backend."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def send_request(
    process: subprocess.Popen[str],
    request: dict[str, Any],
    stop_when,
) -> list[dict[str, Any]]:
    """Send one request and collect protocol messages until a stop condition matches."""

    if process.stdin is None or process.stdout is None:
        raise RuntimeError("Backend process pipes were not created correctly.")

    process.stdin.write(json.dumps(request) + "\n")
    process.stdin.flush()

    messages: list[dict[str, Any]] = []
    while True:
        raw_line = process.stdout.readline()
        if not raw_line:
            raise RuntimeError("Backend process exited before the smoke test finished.")
        message = json.loads(raw_line)
        messages.append(message)
        if stop_when(message):
            return messages


def main() -> int:
    """Exercise the stdio protocol with the mock model backend."""

    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src")
    env["AIIX_MODEL_BACKEND"] = "mock"

    with tempfile.TemporaryDirectory() as temp_dir:
        env["AIIX_DATA_ROOT"] = temp_dir
        process = subprocess.Popen(
            [sys.executable, "-m", "aiix.main", "--mode", "stdio"],
            cwd=repo_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        try:
            status_messages = send_request(
                process,
                {
                    "schema_version": "0.1",
                    "type": "request.backend.status_check",
                    "id": "msg_status",
                    "timestamp": "2026-04-19T00:00:00Z",
                    "direction": "ui_to_backend",
                    "request_id": "req_status",
                    "data": {},
                },
                lambda message: message["type"] == "event.backend.status",
            )
            print("status_check:", [message["type"] for message in status_messages])

            create_messages = send_request(
                process,
                {
                    "schema_version": "0.1",
                    "type": "request.session.create",
                    "id": "msg_create",
                    "timestamp": "2026-04-19T00:00:01Z",
                    "direction": "ui_to_backend",
                    "request_id": "req_create",
                    "data": {
                        "title": "Smoke Test Session",
                        "session_config": {
                            "model": "gpt-smoke",
                            "system_prompt": "Use the smoke test session config."
                        },
                    },
                },
                lambda message: message["type"] == "event.session.status",
            )
            session_id = create_messages[0]["session_id"]
            print("session_create:", session_id)

            run_messages = send_request(
                process,
                {
                    "schema_version": "0.1",
                    "type": "request.run.message",
                    "id": "msg_run",
                    "timestamp": "2026-04-19T00:00:02Z",
                    "direction": "ui_to_backend",
                    "request_id": "req_run",
                    "session_id": session_id,
                    "data": {
                        "content": "Hello from the smoke test.",
                    },
                },
                lambda message: message["type"] == "event.run.response",
            )
            final_response = run_messages[-1]["data"]["content"]
            print("run_message:", final_response)
            print("smoke test passed")
            return 0
        finally:
            process.terminate()
            process.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
