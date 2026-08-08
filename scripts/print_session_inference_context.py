"""Print the model-facing inference context for one persisted aiix session.

The payload is generated locally without making a model request or modifying the
session. Pass ``--message`` to simulate the next user turn in memory only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.inference_context import build_session_inference_context  # noqa: E402

DEFAULT_SESSION_ID = "sess_67e881c4b0d7"


def _default_workspace() -> Path:
    """Return the configured aiix workspace without creating it."""

    configured = os.getenv("AIIX_HOME")
    if configured and configured.strip():
        return Path(configured).expanduser().resolve()
    return (Path.home() / ".aiix").resolve()


def _resolve_session_reference(
    reference: str,
    workspace_override: Path | None,
) -> tuple[Path, str]:
    """Resolve a session id or ``sessions/<id>[.json]`` path."""

    candidate = Path(reference).expanduser()
    looks_like_session_path = candidate.parent.name.lower() == "sessions"
    if candidate.suffix.lower() == ".json" or looks_like_session_path:
        workspace = (
            workspace_override.expanduser().resolve()
            if workspace_override is not None
            else candidate.parent.parent.resolve()
        )
        session_id = candidate.stem if candidate.suffix else candidate.name
        return workspace, session_id

    workspace = (
        workspace_override.expanduser().resolve()
        if workspace_override is not None
        else _default_workspace()
    )
    session_id = reference.removesuffix(".json").strip()
    if not session_id:
        raise ValueError("The session id must not be empty.")
    return workspace, session_id


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser for this inspection utility."""

    parser = argparse.ArgumentParser(
        description=(
            "Print aiix's prepared and provider-specific inference context for "
            "a persisted session without calling the model."
        )
    )
    parser.add_argument(
        "session",
        nargs="?",
        default=DEFAULT_SESSION_ID,
        help="Session id or path under a sessions directory.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        help="aiix workspace root; defaults to AIIX_HOME or ~/.aiix.",
    )
    parser.add_argument(
        "--message",
        help=(
            "Append a non-persisted user message before preparing context, "
            "simulating the next inference call."
        ),
    )
    parser.add_argument(
        "--view",
        choices=("all", "prepared", "provider"),
        default="all",
        help="Select which context representation to print (default: all).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Load a durable session and print its regenerated inference context."""

    args = build_parser().parse_args(argv)
    try:
        workspace, session_id = _resolve_session_reference(
            args.session,
            args.workspace,
        )
        session_file = workspace / "sessions" / f"{session_id}.json"
        if not session_file.is_file():
            raise ValueError(f"Session file not found: {session_file}")
        output = build_session_inference_context(
            workspace,
            session_id,
            appended_message=args.message,
            view=args.view,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
