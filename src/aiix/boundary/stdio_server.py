"""Simple stdio server for the aiix prototype protocol."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TextIO

from aiix.bootstrap import build_application
from aiix.config.session_config import SessionConfigurationError
from aiix.domain.protocol import (
    ProtocolMessage,
    build_backend_status_event,
    build_error_signal,
    build_run_response_event,
    build_run_status_event,
    build_session_status_event,
    build_signal_accepted,
)

APP = build_application(Path.cwd() / "data")


def emit_message(message: ProtocolMessage, output_stream: TextIO) -> None:
    """Write one protocol message as newline-delimited JSON.

    Keeping this as a small function makes it easy to replace stdout later
    without changing the rest of the server loop.
    """

    output_stream.write(json.dumps(message.to_dict(), ensure_ascii=True) + "\n")
    output_stream.flush()


def handle_message(request: ProtocolMessage, output_stream: TextIO) -> None:
    """Handle one incoming protocol request.

    The prototype only implements the smallest useful request first:
    `request.backend.status_check`.
    Every other request currently returns a structured `signal.error` so the
    transport contract stays valid while the rest of the runtime is unfinished.
    """

    if request.type == "request.backend.status_check":
        emit_message(build_signal_accepted(request), output_stream)
        emit_message(build_backend_status_event(request, status="ready"), output_stream)
        return

    if request.type == "request.session.create":
        session_config = request.data.get("session_config")
        if session_config is not None and not isinstance(session_config, dict):
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="Field 'session_config' must be an object when provided.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        title = str(request.data.get("title") or "New Session")
        session = APP.session_service.create_session(title=title, session_config=session_config)
        emit_message(
            build_signal_accepted(
                request,
                session_id=session.session_id,
                summary="Session created.",
            ),
            output_stream,
        )
        emit_message(
            build_session_status_event(request, session_id=session.session_id, status="created"),
            output_stream,
        )
        return

    if request.type == "request.run.message":
        content = request.data.get("content")
        if not isinstance(content, str) or not content.strip():
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="Field 'content' must be a non-empty string.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        session_config = request.data.get("session_config")
        if session_config is not None and not isinstance(session_config, dict):
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="Field 'session_config' must be an object when provided.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        session_id = request.session_id or request.data.get("session_id")
        created_session = False
        try:
            if session_id:
                APP.session_service.get_session(str(session_id))
                if session_config:
                    APP.session_service.update_session_config(str(session_id), session_config)
            else:
                title = str(request.data.get("title") or content.strip()[:40] or "New Session")
                session = APP.session_service.create_session(title=title, session_config=session_config)
                session_id = session.session_id
                created_session = True

            emit_message(
                build_signal_accepted(
                    request,
                    session_id=str(session_id),
                    summary="Run accepted.",
                ),
                output_stream,
            )
            if created_session:
                emit_message(
                    build_session_status_event(request, session_id=str(session_id), status="created"),
                    output_stream,
                )

            result = APP.runtime.run_message_with_config(
                session_id=str(session_id),
                user_message=content,
                session_config=session_config,
            )
            emit_message(
                build_run_status_event(
                    request,
                    session_id=result.session_id,
                    run_id=result.run_id,
                    status="completed",
                ),
                output_stream,
            )
            emit_message(
                build_run_response_event(
                    request,
                    session_id=result.session_id,
                    run_id=result.run_id,
                    content=result.response_text,
                ),
                output_stream,
            )
            return
        except (SessionConfigurationError, RuntimeError) as exc:
            emit_message(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                ),
                output_stream,
            )
            return

    if request.type == "request.session.stop":
        session_id = request.session_id or request.data.get("session_id")
        if not session_id:
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="A session_id is required to stop a session.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        try:
            APP.session_service.touch_session(str(session_id), status="stopped")
            emit_message(
                build_signal_accepted(
                    request,
                    session_id=str(session_id),
                    summary="Session stopped.",
                ),
                output_stream,
            )
            emit_message(
                build_session_status_event(request, session_id=str(session_id), status="stopped"),
                output_stream,
            )
            return
        except RuntimeError as exc:
            emit_message(
                build_error_signal(
                    request=request,
                    code="REQUEST_FAILED",
                    message=str(exc),
                    recoverable=True,
                ),
                output_stream,
            )
            return

    if request.type == "request.run.stop":
        session_id = request.session_id or request.data.get("session_id")
        if not session_id:
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="A session_id is required to stop a run.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        active_run = APP.run_service.get_active_run(str(session_id))
        if active_run is None:
            emit_message(
                build_error_signal(
                    request=request,
                    code="INVALID_REQUEST",
                    message="No active run exists for the requested session.",
                    recoverable=True,
                ),
                output_stream,
            )
            return

        APP.run_service.interrupt_run(active_run.run_id)
        emit_message(
            build_signal_accepted(
                request,
                session_id=str(session_id),
                run_id=active_run.run_id,
                summary="Run interrupted.",
            ),
            output_stream,
        )
        emit_message(
            build_run_status_event(
                request,
                session_id=str(session_id),
                run_id=active_run.run_id,
                status="interrupted",
            ),
            output_stream,
        )
        return

    emit_message(
        build_error_signal(
            request=request,
            code="NOT_IMPLEMENTED",
            message=f"Request type '{request.type}' is not implemented yet.",
            recoverable=True,
        ),
        output_stream,
    )


def run_stdio_server(
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
) -> int:
    """Run the newline-delimited stdio server loop.

    The function intentionally stays small so future work can add application
    services without rewriting the boundary contract from scratch.
    """

    active_input = input_stream or sys.stdin
    active_output = output_stream or sys.stdout

    for raw_line in active_input:
        line = raw_line.strip()
        if not line:
            # Empty lines are ignored so accidental whitespace does not break the loop.
            continue

        try:
            payload = json.loads(line)
            request = ProtocolMessage.from_dict(payload)
            handle_message(request, active_output)
        except Exception as exc:  # noqa: BLE001
            # The server cannot correlate malformed input safely, so it emits a
            # standalone protocol error message that the caller can still inspect.
            fallback = ProtocolMessage.build_standalone_error(
                code="INVALID_MESSAGE",
                message=str(exc),
            )
            emit_message(fallback, active_output)

    return 0
