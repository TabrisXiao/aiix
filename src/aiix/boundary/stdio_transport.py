"""Framed stdio transport helpers for control and stream messages.

The prototype originally used newline-delimited JSON only. Tool stdout/stderr
streaming needs a separate payload shape, so this module adds a small framed
transport that can carry both JSON control messages and raw text chunks.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, BinaryIO

FRAME_SEPARATOR = b"\r\n"
HEADER_SEPARATOR = b": "
JSON_CONTENT_TYPE = "application/json"
TEXT_CONTENT_TYPE = "text/plain"


@dataclass(slots=True)
class StdioFrame:
    """Represent one framed stdio payload."""

    content_type: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


def write_frame(output_stream: BinaryIO, frame: StdioFrame) -> None:
    """Write one framed payload to the output stream.

    The frame uses simple RFC-style headers followed by a blank line and the
    raw body bytes. This keeps control and stream messages on the same channel
    while still making them distinguishable.
    """

    headers = dict(frame.headers)
    headers["Content-Type"] = frame.content_type
    headers["Content-Length"] = str(len(frame.body))

    for name, value in headers.items():
        output_stream.write(name.encode("ascii") + HEADER_SEPARATOR + value.encode("utf-8") + FRAME_SEPARATOR)
    output_stream.write(FRAME_SEPARATOR)
    output_stream.write(frame.body)
    output_stream.flush()


def write_json_frame(output_stream: BinaryIO, payload: dict[str, Any]) -> None:
    """Serialize and write one JSON control message frame."""

    body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    write_frame(output_stream, StdioFrame(content_type=JSON_CONTENT_TYPE, body=body))


def write_text_frame(
    output_stream: BinaryIO,
    text: str,
    headers: dict[str, str] | None = None,
) -> None:
    """Serialize and write one plain-text stream frame."""

    write_frame(
        output_stream,
        StdioFrame(
            content_type=TEXT_CONTENT_TYPE,
            headers=headers or {},
            body=text.encode("utf-8"),
        ),
    )


def read_frame(input_stream: BinaryIO) -> StdioFrame | None:
    """Read the next framed payload from the input stream.

    Returns `None` when the stream reaches EOF before a new frame starts.
    """

    headers: dict[str, str] = {}

    while True:
        raw_line = input_stream.readline()
        if raw_line == b"":
            return None if not headers else _raise_incomplete_frame("Unexpected EOF in headers.")

        if raw_line in {b"\n", b"\r\n"}:
            break

        stripped_line = raw_line.rstrip(b"\r\n")
        if HEADER_SEPARATOR not in stripped_line:
            raise ValueError(f"Invalid stdio frame header line: {stripped_line!r}")
        raw_name, raw_value = stripped_line.split(HEADER_SEPARATOR, 1)
        headers[raw_name.decode("ascii")] = raw_value.decode("utf-8")

    content_length = headers.get("Content-Length")
    if content_length is None:
        raise ValueError("Missing required frame header: Content-Length")

    try:
        body_length = int(content_length)
    except ValueError as exc:
        raise ValueError(f"Invalid Content-Length value: {content_length!r}") from exc

    body = input_stream.read(body_length)
    if len(body) != body_length:
        raise ValueError("Unexpected EOF while reading frame body.")

    content_type = headers.get("Content-Type", JSON_CONTENT_TYPE)
    return StdioFrame(content_type=content_type, headers=headers, body=body)


def parse_json_frame(frame: StdioFrame) -> dict[str, Any]:
    """Parse one JSON frame body into a dictionary."""

    if frame.content_type != JSON_CONTENT_TYPE:
        raise ValueError(f"Expected {JSON_CONTENT_TYPE}, got {frame.content_type!r}")

    payload = json.loads(frame.body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("JSON frame body must decode to an object.")
    return payload


def parse_text_frame(frame: StdioFrame) -> str:
    """Decode one text frame body into a UTF-8 string."""

    if frame.content_type != TEXT_CONTENT_TYPE:
        raise ValueError(f"Expected {TEXT_CONTENT_TYPE}, got {frame.content_type!r}")
    return frame.body.decode("utf-8")


def _raise_incomplete_frame(message: str) -> None:
    """Raise a consistent transport error for incomplete frame reads."""

    raise ValueError(message)
