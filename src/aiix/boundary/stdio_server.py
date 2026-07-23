"""Framed stdio transport adapter for the aiix backend.

This module is intentionally thin. It owns only the wire format: it reads framed
requests from stdin, hands each parsed request to the always-on `ApplicationCore`,
and writes the core's replies back as frames on stdout. All orchestration —
sessions, runs, interruption, busy handling, and concurrency — lives in the core.

The reader loop stays responsive: `core.handle()` services fast requests inline
and offloads runs to worker threads, so the loop keeps reading (and can service a
`request.run.stop` or a status check) while a run is still executing. A shared
lock serializes frame writes so the reader thread and run workers never interleave
output.
"""

from __future__ import annotations

import sys
import threading
from typing import BinaryIO

from aiix.application.core import ApplicationCore, OutputChannel
from aiix.bootstrap import build_application
from aiix.domain.protocol import ProtocolMessage

from .stdio_transport import (
    JSON_CONTENT_TYPE,
    parse_json_frame,
    read_frame,
    write_json_frame,
    write_text_frame,
)


class StdioOutputChannel(OutputChannel):
    """Write core replies to an output stream as framed stdio messages.

    Writes are guarded by a lock because the core emits from several threads at
    once: fast requests answer on the reader thread while run workers stream
    events. Serializing here keeps each frame's headers and body contiguous.
    """

    def __init__(self, output_stream: BinaryIO) -> None:
        """Store the output stream and create the write lock."""

        self._output_stream = output_stream
        self._lock = threading.Lock()

    def send_control(self, message: ProtocolMessage) -> None:
        """Write one control-plane protocol message as a framed JSON payload."""

        with self._lock:
            write_json_frame(self._output_stream, message.to_dict())

    def send_stream(self, headers: dict[str, str], content: str) -> None:
        """Write one stream-plane stdout/stderr chunk frame."""

        with self._lock:
            write_text_frame(self._output_stream, content, headers=headers)


def run_stdio_server(
    input_stream: BinaryIO | None = None,
    output_stream: BinaryIO | None = None,
) -> int:
    """Run the framed stdio server loop against the always-on application core."""

    active_input = input_stream or sys.stdin.buffer
    active_output = output_stream or sys.stdout.buffer

    channel = StdioOutputChannel(active_output)
    # data_root is left to bootstrap so `AIIX_DATA_ROOT` (set by the interface
    # layer to the workspace's sessions folder) is honored; it falls back to
    # `cwd/data` when unset.
    core = ApplicationCore(build_application(), channel)

    try:
        while True:
            try:
                frame = read_frame(active_input)
                if frame is None:
                    break
                if frame.content_type != JSON_CONTENT_TYPE:
                    raise ValueError(f"Unsupported incoming content type: {frame.content_type}")

                payload = parse_json_frame(frame)
                request = ProtocolMessage.from_dict(payload)
                core.handle(request)
            except Exception as exc:  # noqa: BLE001
                fallback = ProtocolMessage.build_standalone_error(
                    code="INVALID_MESSAGE",
                    message=str(exc),
                )
                channel.send_control(fallback)
    finally:
        core.shutdown()

    return 0
