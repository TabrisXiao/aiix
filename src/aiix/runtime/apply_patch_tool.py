"""Workspace-scoped structured patch tool for coding agents."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

APPLY_PATCH_TOOL_NAME = "apply_patch"
APPLY_PATCH_TOOL_DEFINITION = ToolDefinition(
    name=APPLY_PATCH_TOOL_NAME,
    description=(
        "Apply a context-aware patch to files inside the agent workspace. Use "
        "the exact *** Begin Patch format with one or more headers such as "
        "'*** Add File: path', '*** Update File: path', or "
        "'*** Delete File: path'. The colon before each relative path is "
        "required. Update sections contain @@ hunks "
        "whose lines begin with a space (context), - (remove), or + (add). "
        "Paths must be relative to the workspace."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "patch": {
                "type": "string",
                "description": (
                    "Structured patch text beginning with '*** Begin Patch' "
                    "and ending with '*** End Patch'."
                ),
            }
        },
        "required": ["patch"],
    },
)

_BEGIN_MARKER = "*** Begin Patch"
_END_MARKER = "*** End Patch"
_ADD_PREFIX = "*** Add File: "
_UPDATE_PREFIX = "*** Update File: "
_DELETE_PREFIX = "*** Delete File: "
_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@(?:.*)?$")


class PatchError(ValueError):
    """Raised when a structured patch cannot be applied safely."""


@dataclass(frozen=True, slots=True)
class PatchOperation:
    """Describe one parsed file operation."""

    action: str
    path: str
    body: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedChange:
    """Hold one fully validated filesystem change before mutation begins."""

    action: str
    path: str
    target: Path
    original: bytes | None
    replacement: bytes | None


def execute_apply_patch_tool(
    payload: dict[str, object],
    context: ToolExecutionContext,
) -> ToolResult:
    """Parse, validate, and write one workspace-scoped structured patch."""

    raw_patch = payload.get("patch")
    if not isinstance(raw_patch, str) or not raw_patch.strip():
        return _failure("Missing required string field 'patch'.")
    if not context.workspace:
        return _failure("The apply_patch tool requires an agent workspace.")

    try:
        workspace = Path(context.workspace).expanduser().resolve(strict=True)
        if not workspace.is_dir():
            raise PatchError("The agent workspace is not a directory.")
        operations = parse_patch(raw_patch)
        changes = prepare_changes(workspace, operations)
        _verify_unchanged(changes)
        _commit_changes(changes)
    except (OSError, UnicodeError, PatchError) as exc:
        return _failure(str(exc))

    return ToolResult(
        tool_name=APPLY_PATCH_TOOL_NAME,
        success=True,
        output={
            "workspace": str(workspace),
            "changed_files": [
                {"path": change.path, "action": change.action}
                for change in changes
            ],
        },
    )


def parse_patch(raw_patch: str) -> list[PatchOperation]:
    """Parse the small, model-friendly ``*** Begin Patch`` language."""

    lines = raw_patch.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[-1]:
        lines.pop()
    if not lines or lines[0] != _BEGIN_MARKER:
        raise PatchError(f"Patch must begin with '{_BEGIN_MARKER}'.")
    if lines[-1] != _END_MARKER:
        raise PatchError(f"Patch must end with '{_END_MARKER}'.")

    operations: list[PatchOperation] = []
    index = 1
    while index < len(lines) - 1:
        header = lines[index]
        action, path = _parse_operation_header(header)
        index += 1
        body: list[str] = []
        while index < len(lines) - 1 and not _is_operation_header(lines[index]):
            body.append(lines[index])
            index += 1
        if action == "delete" and body:
            raise PatchError(f"Delete section for '{path}' must not have a body.")
        operations.append(PatchOperation(action=action, path=path, body=tuple(body)))

    if not operations:
        raise PatchError("Patch must contain at least one file operation.")
    paths = [operation.path for operation in operations]
    if len(paths) != len(set(paths)):
        raise PatchError("A patch may target each file only once.")
    return operations


def prepare_changes(
    workspace: Path,
    operations: list[PatchOperation],
) -> list[PreparedChange]:
    """Resolve paths and compute every replacement before writing any file."""

    changes: list[PreparedChange] = []
    resolved_targets: set[Path] = set()
    for operation in operations:
        target = _resolve_target(workspace, operation.path)
        if target in resolved_targets:
            raise PatchError("Multiple patch paths resolve to the same file.")
        resolved_targets.add(target)

        if operation.action == "add":
            if target.exists() or target.is_symlink():
                raise PatchError(f"Cannot add existing file: {operation.path}")
            replacement = _build_added_file(operation)
            original = None
        elif operation.action == "update":
            original = _read_regular_file(target, operation.path)
            replacement = _build_updated_file(original, operation)
        else:
            original = _read_regular_file(target, operation.path)
            replacement = None

        changes.append(
            PreparedChange(
                action=operation.action,
                path=operation.path,
                target=target,
                original=original,
                replacement=replacement,
            )
        )
    return changes


def _parse_operation_header(header: str) -> tuple[str, str]:
    for prefix, action in (
        (_ADD_PREFIX, "add"),
        (_UPDATE_PREFIX, "update"),
        (_DELETE_PREFIX, "delete"),
    ):
        if header.startswith(prefix):
            path = header[len(prefix) :].strip()
            if not path:
                raise PatchError(f"Missing path in patch header: {header}")
            return action, path
        compatibility_prefix = prefix.removesuffix(": ") + " "
        if header.startswith(compatibility_prefix):
            path = header[len(compatibility_prefix) :].strip()
            if path:
                return action, path
    raise PatchError(f"Expected a file operation header, got: {header}")


def _is_operation_header(line: str) -> bool:
    exact_prefixes = (_ADD_PREFIX, _UPDATE_PREFIX, _DELETE_PREFIX)
    compatibility_prefixes = tuple(
        prefix.removesuffix(": ") + " " for prefix in exact_prefixes
    )
    return line.startswith(exact_prefixes + compatibility_prefixes)


def _resolve_target(workspace: Path, raw_path: str) -> Path:
    relative = Path(raw_path)
    if relative.is_absolute() or relative.drive:
        raise PatchError(f"Patch path must be relative: {raw_path}")
    if any(part == ".." for part in relative.parts):
        raise PatchError(f"Patch path cannot contain '..': {raw_path}")

    lexical_target = workspace / relative
    if lexical_target.is_symlink():
        raise PatchError(f"Patch target cannot be a symbolic link: {raw_path}")
    target = lexical_target.resolve(strict=False)
    try:
        target.relative_to(workspace)
    except ValueError as exc:
        raise PatchError(f"Patch path escapes the workspace: {raw_path}") from exc
    if target == workspace:
        raise PatchError("Patch path must identify a file inside the workspace.")
    return target


def _read_regular_file(target: Path, display_path: str) -> bytes:
    if not target.exists():
        raise PatchError(f"File does not exist: {display_path}")
    if not target.is_file() or target.is_symlink():
        raise PatchError(f"Patch target must be a regular file: {display_path}")
    return target.read_bytes()


def _build_added_file(operation: PatchOperation) -> bytes:
    added_lines: list[str] = []
    for line in operation.body:
        if not line.startswith("+"):
            raise PatchError(
                f"Every line in an Add File section must start with '+': "
                f"{operation.path}"
            )
        added_lines.append(line[1:])
    text = "\n".join(added_lines)
    if added_lines:
        text += "\n"
    return text.encode("utf-8")


def _build_updated_file(original: bytes, operation: PatchOperation) -> bytes:
    text = original.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    trailing_newline = normalized.endswith("\n")
    source_lines = normalized.split("\n")
    if trailing_newline:
        source_lines.pop()

    hunks = _parse_hunks(operation)
    cursor = 0
    line_delta = 0
    for header_start, hunk_lines in hunks:
        old_lines = [line[1:] for line in hunk_lines if line[0] in {" ", "-"}]
        new_lines = [line[1:] for line in hunk_lines if line[0] in {" ", "+"}]
        expected = None
        if header_start is not None:
            expected = max(header_start - 1 + line_delta, 0)
        location = _find_hunk(source_lines, old_lines, cursor, expected, operation.path)
        source_lines[location : location + len(old_lines)] = new_lines
        cursor = location + len(new_lines)
        line_delta += len(new_lines) - len(old_lines)

    result = "\n".join(source_lines)
    if trailing_newline:
        result += "\n"
    if newline == "\r\n":
        result = result.replace("\n", "\r\n")
    return result.encode("utf-8")


def _parse_hunks(operation: PatchOperation) -> list[tuple[int | None, list[str]]]:
    if not operation.body:
        raise PatchError(f"Update section has no hunks: {operation.path}")

    hunks: list[tuple[int | None, list[str]]] = []
    index = 0
    while index < len(operation.body):
        header = operation.body[index]
        match = _HUNK_HEADER.match(header)
        if header != "@@" and match is None:
            raise PatchError(f"Expected '@@' hunk header in {operation.path}: {header}")
        header_start = int(match.group(1)) if match is not None else None
        index += 1
        lines: list[str] = []
        while index < len(operation.body) and not operation.body[index].startswith("@@"):
            line = operation.body[index]
            index += 1
            if line == "\\ No newline at end of file":
                continue
            if not line or line[0] not in {" ", "+", "-"}:
                raise PatchError(
                    f"Invalid hunk line in {operation.path}; expected ' ', '+', or '-'."
                )
            lines.append(line)
        if not lines:
            raise PatchError(f"Empty hunk in update for {operation.path}.")
        hunks.append((header_start, lines))
    return hunks


def _find_hunk(
    source_lines: list[str],
    old_lines: list[str],
    cursor: int,
    expected: int | None,
    display_path: str,
) -> int:
    if not old_lines:
        if expected is None:
            raise PatchError(
                f"Insertion-only hunk for {display_path} requires a numbered header."
            )
        if expected > len(source_lines):
            raise PatchError(f"Hunk location is past the end of {display_path}.")
        return expected

    maximum = len(source_lines) - len(old_lines)
    candidates = [
        index
        for index in range(maximum + 1)
        if source_lines[index : index + len(old_lines)] == old_lines
    ]
    if expected is not None and expected in candidates:
        return expected
    later_candidates = [index for index in candidates if index >= cursor]
    if later_candidates:
        if expected is not None:
            return min(later_candidates, key=lambda index: abs(index - expected))
        return later_candidates[0]
    if candidates:
        return min(candidates, key=lambda index: abs(index - (expected or 0)))
    raise PatchError(f"Hunk context did not match file: {display_path}")


def _verify_unchanged(changes: list[PreparedChange]) -> None:
    """Fail before writing if any target changed during patch preparation."""

    for change in changes:
        if change.original is None:
            if change.target.exists() or change.target.is_symlink():
                raise PatchError(f"File appeared while applying patch: {change.path}")
        elif change.target.read_bytes() != change.original:
            raise PatchError(f"File changed while applying patch: {change.path}")


def _commit_changes(changes: list[PreparedChange]) -> None:
    """Write prepared replacements, then perform requested deletions."""

    for change in changes:
        if change.replacement is None:
            continue
        change.target.parent.mkdir(parents=True, exist_ok=True)
        temporary = change.target.with_name(
            f".{change.target.name}.aiix-patch-{uuid4().hex}.tmp"
        )
        try:
            temporary.write_bytes(change.replacement)
            if change.original is not None:
                os.chmod(temporary, stat.S_IMODE(change.target.stat().st_mode))
            os.replace(temporary, change.target)
        finally:
            if temporary.exists():
                temporary.unlink()

    for change in changes:
        if change.replacement is None:
            change.target.unlink()


def _failure(error: str) -> ToolResult:
    return ToolResult(
        tool_name=APPLY_PATCH_TOOL_NAME,
        success=False,
        error=error,
    )
