"""Test the interactive (prompt_toolkit) CLI path with a piped key stream.

Uses prompt_toolkit's own test harness (`create_pipe_input` + `create_app_session`
+ `DummyOutput`) to feed keystrokes into a real `PromptSession`, then runs the
shared CLI loop (`_serve`) over the in-process orchestrator and asserts it processes
a message and quits on `/q`.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix_cli.app import _serve  # noqa: E402
from aiix.orchestration.event_contract import Event, EventType  # noqa: E402
from aiix_interface import (  # noqa: E402
    EventBus,
    GatewayClient,
    InMemorySecretStore,
    InterfaceConfig,
    InterfaceProtocol,
)


class _RecordingRenderer:
    """Minimal renderer that records rendered IO items instead of printing."""

    _raw = False

    def __init__(self) -> None:
        self.items: list = []

    def set_interactive(self, value: bool) -> None:
        _ = value

    def render_item(self, item) -> None:
        self.items.append(item)

    def reply_texts(self) -> list[str]:
        texts = []
        for item in self.items:
            if isinstance(item, Event) and item.type is EventType.RUN_RESPONSE:
                texts.append(getattr(item.payload, "content", ""))
        return texts


def main() -> int:
    os.environ["AIIX_MODEL_BACKEND"] = "mock"

    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        config = InterfaceConfig.load()
        config.ensure_workspace()
        bus = EventBus()
        orchestrator, _ = build_orchestrator(bus=bus)
        secret_store = InMemorySecretStore()
        secret_store.set_secret("aiix", "openai_api_key", "old-cli-secret")
        client = GatewayClient(config, bus, secret_store=secret_store)
        protocol = InterfaceProtocol(client)
        renderer = _RecordingRenderer()

        with create_pipe_input() as pipe_input:
            pipe_input.send_text(
                "hi there\n"
                "/secret.set openai_api_key new-cli-sensitive\n"
                "yes\n"
                "/q\n"
            )
            with create_app_session(input=pipe_input, output=DummyOutput()):
                session: PromptSession = PromptSession()
                return_code = _serve(
                    client,
                    protocol,
                    bus,
                    orchestrator,
                    renderer,
                    read_line=lambda prompt: session.prompt(prompt),
                    clear_screen=None,
                )

        assert return_code == 0, "interactive loop did not exit cleanly"
        replies = renderer.reply_texts()
        assert any("Mock reply: hi there" in text for text in replies), (
            f"expected the mock reply to be rendered; got {replies}"
        )
        assert (
            secret_store.get_secret("aiix", "openai_api_key")
            == "new-cli-sensitive"
        ), "CLI did not resolve the confirmation continuation"
        assert "new-cli-sensitive" not in repr(renderer.items), (
            "secret value leaked into the renderer contract"
        )
        print("CLI confirmation continuation: ok")
        print("prompt_toolkit read a message and /q quit: ok")
        print("cli prompt test passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
