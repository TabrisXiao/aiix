"""Supervisor process for one durable shell job.

This module is launched in a separate Python process. It owns the command
process, log file handles, heartbeat, terminal manifest, and process-tree
cancellation so a detached job can outlive the AIIX frontend/backend process.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_TERMINAL = {"succeeded", "failed", "cancelled", "lost"}


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"Expected an object in {path.name}.")
    return payload


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    for attempt in range(20):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.02)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tail(path: Path, limit: int) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - limit))
            data = handle.read(limit)
    except OSError:
        return "", False
    return data.decode("utf-8", errors="replace"), size > limit


def _terminate_tree(process: subprocess.Popen[bytes]) -> bool:
    """Terminate and reap the command process tree within a bounded interval."""

    if process.poll() is not None:
        return True
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5.0,
            )
        except subprocess.TimeoutExpired:
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + 2.0
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            return False
    return process.poll() is not None


def _command_invocation(job_dir: Path, command: str) -> tuple[str | list[str], bool]:
    """Return an invocation that preserves the active platform shell grammar.

    ``cmd.exe /c`` does not reliably execute multiline batch syntax. In
    particular, a model-generated block using ``%%i`` can exit zero without
    executing any line. Materialize multiline Windows input as a real batch file
    so its syntax and exit status mean what they would in a ``.cmd`` file.
    Single-line commands retain Python's normal platform shell behavior.
    """

    if os.name == "nt" and ("\n" in command or "\r" in command):
        script_path = job_dir / "command.cmd"
        script_path.write_text(
            command.rstrip("\r\n") + "\n",
            encoding="utf-8",
            newline="\r\n",
        )
        command_shell = os.environ.get("COMSPEC") or os.environ.get("ComSpec") or "cmd.exe"
        return [command_shell, "/d", "/s", "/c", str(script_path)], False
    return command, True


def run(job_dir: Path) -> int:
    manifest_path = job_dir / "job.json"
    result_path = job_dir / "result.json"
    stdout_path = job_dir / "stdout.log"
    stderr_path = job_dir / "stderr.log"
    cancel_path = job_dir / "cancel.request"
    manifest = _read_json(manifest_path)
    heartbeat_interval = max(
        0.25,
        float(manifest.get("heartbeat_interval_seconds", 2.0)),
    )
    tail_bytes = max(1024, int(manifest.get("result_tail_bytes", 32768)))
    requested_at = str(manifest.get("requested_at") or _now())
    started_at = _now()
    process: subprocess.Popen[bytes] | None = None
    cancelled = False
    cancellation_error = "Shell command interrupted."
    launch_error: str | None = None

    try:
        with stdout_path.open("ab", buffering=0) as stdout_handle, stderr_path.open(
            "ab", buffering=0
        ) as stderr_handle:
            invocation, use_platform_shell = _command_invocation(
                job_dir,
                str(manifest["command"]),
            )
            popen_kwargs: dict[str, Any] = {
                "stdout": stdout_handle,
                "stderr": stderr_handle,
                "stdin": subprocess.DEVNULL,
                "shell": use_platform_shell,
                "cwd": manifest.get("working_directory") or None,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            process = subprocess.Popen(invocation, **popen_kwargs)
            manifest.update(
                {
                    "status": "running",
                    "started_at": started_at,
                    "updated_at": started_at,
                    "heartbeat_at": started_at,
                    "supervisor_pid": os.getpid(),
                    "command_pid": process.pid,
                }
            )
            _write_json(manifest_path, manifest)
            next_heartbeat = time.monotonic()
            raw_max_runtime = manifest.get("max_runtime_seconds")
            max_runtime = (
                float(raw_max_runtime) if raw_max_runtime is not None else None
            )
            deadline = (
                time.monotonic() + max_runtime if max_runtime is not None else None
            )
            while process.poll() is None:
                if cancel_path.exists():
                    cancelled = True
                    manifest["status"] = "cancelling"
                    manifest["error"] = cancellation_error
                    manifest["updated_at"] = _now()
                    _write_json(manifest_path, manifest)
                    if not _terminate_tree(process):
                        cancellation_error = (
                            "Shell command interruption could not confirm process exit."
                        )
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    cancelled = True
                    cancellation_error = (
                        "Shell command exceeded max_runtime_seconds."
                    )
                    manifest["status"] = "cancelling"
                    manifest["error"] = cancellation_error
                    manifest["updated_at"] = _now()
                    _write_json(manifest_path, manifest)
                    if not _terminate_tree(process):
                        cancellation_error = (
                            "Shell command exceeded max_runtime_seconds; "
                            "process exit could not be confirmed."
                        )
                    break
                now_monotonic = time.monotonic()
                if now_monotonic >= next_heartbeat:
                    timestamp = _now()
                    manifest.update(
                        {
                            "heartbeat_at": timestamp,
                            "updated_at": timestamp,
                            "stdout_bytes": stdout_path.stat().st_size,
                            "stderr_bytes": stderr_path.stat().st_size,
                        }
                    )
                    _write_json(manifest_path, manifest)
                    next_heartbeat = now_monotonic + heartbeat_interval
                time.sleep(0.1)
            return_code = process.poll()
            if return_code is None:
                return_code = process.wait(timeout=2.0)
    except BaseException as exc:  # noqa: BLE001
        launch_error = str(exc)
        return_code = process.poll() if process is not None else None
        if process is not None and process.poll() is None:
            _terminate_tree(process)
            return_code = process.poll()

    finished_at = _now()
    stdout_bytes = stdout_path.stat().st_size if stdout_path.exists() else 0
    stderr_bytes = stderr_path.stat().st_size if stderr_path.exists() else 0
    stdout_tail, stdout_truncated = _tail(stdout_path, tail_bytes)
    stderr_tail, stderr_truncated = _tail(stderr_path, tail_bytes)
    if cancelled:
        status = "cancelled"
        error = cancellation_error
    elif launch_error is not None:
        status = "failed"
        error = launch_error
    elif return_code == 0:
        status = "succeeded"
        error = None
    else:
        status = "failed"
        error = f"Command exited with code {return_code}."
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        finished = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        duration = max(0.0, (finished - started).total_seconds())
    except ValueError:
        duration = 0.0
    result = {
        "job_id": manifest.get("job_id"),
        "runtime_id": manifest.get("runtime_id"),
        "status": status,
        "return_code": return_code,
        "requested_at": requested_at,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": round(duration, 3),
        "stdout_bytes": stdout_bytes,
        "stderr_bytes": stderr_bytes,
        "error": error,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
    }
    _write_json(result_path, result)
    manifest.update(
        {
            "status": status,
            "return_code": return_code,
            "error": error,
            "updated_at": finished_at,
            "heartbeat_at": finished_at,
            "finished_at": finished_at,
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
        }
    )
    if bool(manifest.get("detached")) and not isinstance(
        manifest.get("notification"), dict
    ):
        job_id = str(manifest.get("job_id"))
        manifest["notification"] = {
            "notification_id": (
                "info_job_completion_"
                + job_id.removeprefix("runtime_job_")
            ),
            "state": "pending",
            "target_runtime_id": str(
                manifest.get("notification_target_runtime_id")
                or manifest.get("source_runtime_id")
            ),
            "created_at": finished_at,
            "delivered_at": None,
        }
    _write_json(manifest_path, manifest)
    return 0 if status in _TERMINAL else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job-dir", required=True)
    args = parser.parse_args(argv)
    return run(Path(args.job_dir).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
