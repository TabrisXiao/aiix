"""Verify the shared option interaction and its CLI presentation/resolution."""

from __future__ import annotations

import io
import threading
from collections import deque

from aiix.orchestration.event_contract import Source, ToolCallRequested, build_workflow_package
from aiix.orchestration.ports import InterfaceEndpoint
from aiix_cli.app import _resolve_cli_interaction, _resolve_queued_tool_interaction
from aiix_cli.renderer import CliRenderer
from aiix_interface import InterfaceResponse, UserInteraction, confirmation_interaction


class _Protocol:
    """Record interaction resolutions without composing a backend."""

    def __init__(self) -> None:
        self.confirmations: list[tuple[str, bool]] = []
        self.tools: list[tuple[str, str, str | None]] = []

    def resolve_confirmation(self, interaction_id: str, accepted: bool) -> InterfaceResponse:
        self.confirmations.append((interaction_id, accepted))
        return InterfaceResponse(
            kind="internal_command",
            status={"ok": True, "code": "TEST"},
            message={"role": "system", "text": "resolved"},
        )

    def confirm_tool(
        self,
        signature: str,
        decision: str,
        rejection_reason: str | None = None,
    ) -> str:
        self.tools.append((signature, decision, rejection_reason))
        return "request_test"


def main() -> int:
    """Exercise numbered choices, safe defaults, and free-form direction."""

    tool_interaction = confirmation_interaction(
        "sig_tool",
        "Approve the shell command?",
        include_other=True,
    )
    assert UserInteraction.from_dict(tool_interaction.to_dict()) == tool_interaction
    assert tool_interaction.numbered_lines() == (
        "-> 1. approve",
        "   2. deny",
        "   3. others",
    )
    assert tool_interaction.option_for_number("3").requires_direction

    protocol = _Protocol()
    local_interaction = confirmation_interaction(
        "confirm_local",
        "Clear the secret?",
        include_other=False,
    )
    response = InterfaceResponse(
        kind="internal_command",
        status={"ok": False, "code": "CONFIRMATION_REQUIRED"},
        message={"role": "system", "text": local_interaction.prompt},
        data={"interaction": local_interaction.to_dict()},
        directive="interact",
    )
    prompts: list[str] = []
    _resolve_cli_interaction(
        protocol,  # type: ignore[arg-type]
        response,
        lambda prompt: prompts.append(prompt) or "1",
    )
    assert protocol.confirmations == [("confirm_local", True)]
    assert "-> 1. approve" in prompts[0] and "2. deny" in prompts[0]

    queued: deque[UserInteraction] = deque([tool_interaction])
    queued_lock = threading.Lock()
    handled, ended = _resolve_queued_tool_interaction(
        "3",
        protocol,  # type: ignore[arg-type]
        lambda prompt: "Use a read-only command instead",
        queued,
        queued_lock,
    )
    assert handled and not ended
    assert protocol.tools == [
        ("sig_tool", "reject", "Use a read-only command instead")
    ]
    assert not queued

    stream = io.StringIO()
    renderer = CliRenderer(output_stream=stream, simple=True)
    renderer.set_interactive(True)
    renderer.render_item(
        build_workflow_package(
            InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED,
            ToolCallRequested(
                signature="sig_render",
                tool_name="shell_command",
                arguments={"command": "echo hello"},
                requires_confirmation=True,
                confirmation_options=("approve", "reject"),
            ),
            source=Source.AGENT_RUNTIME,
            signature="request_render",
            session_id="sess_render",
            final=False,
        )
    )
    rendered = stream.getvalue()
    assert "Approve the shell command?" in rendered
    assert "-> 1. approve" in rendered
    assert "2. deny" in rendered
    assert "3. others" in rendered
    assert "/tool.confirm" not in rendered

    print("shared user interaction checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
