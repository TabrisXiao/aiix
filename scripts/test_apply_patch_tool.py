"""Focused checks for the workspace-scoped apply_patch tool."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.runtime.apply_patch_tool import APPLY_PATCH_TOOL_NAME  # noqa: E402
from aiix.runtime.shell_tool import build_default_tool_registry  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary_directory:
        workspace = Path(temporary_directory)
        source = workspace / "notes.txt"
        source.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
        registry = build_default_tool_registry()
        context = ToolExecutionContext(
            signature="sig_tool_patch_test",
            workspace=str(workspace),
        )

        definitions = {definition.name for definition in registry.list_definitions()}
        assert definitions == {"apply_patch"}

        result = registry.call(
            APPLY_PATCH_TOOL_NAME,
            {
                "patch": """*** Begin Patch
*** Update File: notes.txt
@@
 alpha
-beta
+beta two
 gamma
*** Add File: nested/new.txt
+first
+second
*** End Patch"""
            },
            context,
        )
        assert result.success, result.error
        assert source.read_bytes() == b"alpha\r\nbeta two\r\ngamma\r\n"
        assert (workspace / "nested" / "new.txt").read_text(encoding="utf-8") == (
            "first\nsecond\n"
        )
        assert result.output["changed_files"] == [
            {"path": "notes.txt", "action": "update"},
            {"path": "nested/new.txt", "action": "add"},
        ]

        mismatch = registry.call(
            APPLY_PATCH_TOOL_NAME,
            {
                "patch": """*** Begin Patch
*** Update File: notes.txt
@@
-missing line
+replacement
*** End Patch"""
            },
            context,
        )
        assert not mismatch.success
        assert "did not match" in (mismatch.error or "")
        assert source.read_bytes() == b"alpha\r\nbeta two\r\ngamma\r\n"

        escape = registry.call(
            APPLY_PATCH_TOOL_NAME,
            {
                "patch": """*** Begin Patch
*** Add File: ../outside.txt
+nope
*** End Patch"""
            },
            context,
        )
        assert not escape.success
        assert "cannot contain '..'" in (escape.error or "")
        assert not (workspace.parent / "outside.txt").exists()

        old_header = registry.call(
            APPLY_PATCH_TOOL_NAME,
            {
                "patch": """*** Begin Patch
*** Update File notes.txt
@@
-alpha
+old spelling
*** End Patch"""
            },
            context,
        )
        assert not old_header.success
        assert "Expected a file operation header" in (old_header.error or "")
        assert source.read_bytes() == b"alpha\r\nbeta two\r\ngamma\r\n"

        delete = registry.call(
            APPLY_PATCH_TOOL_NAME,
            {
                "patch": """*** Begin Patch
*** Delete File: nested/new.txt
*** End Patch"""
            },
            context,
        )
        assert delete.success, delete.error
        assert not (workspace / "nested" / "new.txt").exists()

    print("apply_patch tool checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
