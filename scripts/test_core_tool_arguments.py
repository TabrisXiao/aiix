"""Checks for schema-driven positional direct-tool argument parsing."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix_interface.commands import (  # noqa: E402
    parse_tool_call_arguments,
    positional_tool_arguments,
)


def _expect_error(raw: str, schema: dict[str, object]) -> None:
    try:
        parse_tool_call_arguments(raw, schema)
    except ValueError:
        return
    raise AssertionError(f"Expected argument parsing to fail: {raw!r}")


def main() -> int:
    schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "count": {"type": "integer"},
            "ratio": {"type": "number"},
            "enabled": {"type": "boolean"},
            "options": {"type": "object"},
            "items": {"type": "array"},
            "nothing": {"type": "null"},
            "mode": {"type": "string", "enum": ["fast", "safe"]},
            "note": {"type": "string"},
        },
        "required": [
            "text",
            "count",
            "ratio",
            "enabled",
            "options",
            "items",
            "nothing",
            "mode",
        ],
    }
    parsed = parse_tool_call_arguments(
        '"hello world" 7 2.5 TRUE \'{"x":1}\' \'[1,2]\' null fast "optional note"',
        schema,
    )
    assert parsed == {
        "text": "hello world",
        "count": 7,
        "ratio": 2.5,
        "enabled": True,
        "options": {"x": 1},
        "items": [1, 2],
        "nothing": None,
        "mode": "fast",
        "note": "optional note",
    }
    assert positional_tool_arguments(schema)[-1] == {
        "name": "note",
        "required": False,
        "type": "string",
    }

    required_only = parse_tool_call_arguments(
        'plain 1 1 false \'{}\' \'[]\' null safe',
        schema,
    )
    assert "note" not in required_only
    assert required_only["enabled"] is False

    _expect_error("too few", schema)
    _expect_error(
        'plain 1 1 true \'{}\' \'[]\' null invalid',
        schema,
    )
    _expect_error(
        'plain 1 nan true \'{}\' \'[]\' null fast',
        schema,
    )
    _expect_error(
        'plain 1 1 maybe \'{}\' \'[]\' null fast',
        schema,
    )
    _expect_error(
        'plain 1 1 true \'[]\' \'[]\' null fast',
        schema,
    )
    _expect_error(
        'plain 1 1 true \'{}\' \'{}\' null fast',
        schema,
    )
    _expect_error(
        'plain 1 1 true \'{}\' \'[]\' nope fast',
        schema,
    )
    _expect_error(
        'plain 1 1 true \'{}\' \'[]\' null fast note extra',
        schema,
    )
    _expect_error('"unterminated', {"properties": {}})

    print("core tool argument parsing checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
