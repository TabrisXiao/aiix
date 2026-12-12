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
import threading
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.bootstrap import build_orchestrator  # noqa: E402
from aiix_cli.app import _build_cli_key_bindings, _serve  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage  # noqa: E402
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
        self.interrupted = threading.Event()
        self.replied = threading.Event()

    def set_interactive(self, value: bool) -> None:
        _ = value

    def render_item(self, item) -> None:
        self.items.append(item)
        if isinstance(item, PortPackage) and item.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE:
            if getattr(item.payload, "mode", None) == "interrupted":
                self.interrupted.set()
            else:
                self.replied.set()

    def reply_texts(self) -> list[str]:
        texts = []
        for item in self.items:
            if (
                isinstance(item, PortPackage)
                and item.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            ):
                texts.append(getattr(item.payload, "content", ""))
        return texts

    def saw_interrupted_run(self) -> bool:
        """Return whether the renderer received an interrupted terminal event."""

        return any(
            isinstance(item, PortPackage)
            and item.data_type is InterfaceEndpoint.PortDataType.RUN_RESPONSE
            and getattr(item.payload, "mode", None) == "interrupted"
            for item in self.items
        )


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
        from paused_gateway import PausedGateway
        gateway = PausedGateway()
        orchestrator, _ = build_orchestrator(bus=bus, model_gateway=gateway)
        gateway.release_on_interrupt(orchestrator)
        secret_store = InMemorySecretStore()
        secret_store.set_secret("aiix", "openai_api_key", "old-cli-secret")
        client = GatewayClient(
            config,
            bus,
            secret_store=secret_store,
            core_tool_service=orchestrator,
        )
        protocol = InterfaceProtocol(client)
        renderer = _RecordingRenderer()

        with create_pipe_input() as pipe_input:
            pipe_input.send_text(
                "/secret.set openai_api_key new-cli-sensitive\n"
                "1\n"
                "slow mock inference\n"
            )

            def send_interrupt_and_quit() -> None:
                """Drive Escape and later input according to real run state."""

                assert gateway.inference_started.wait(5)
                pipe_input.send_text("\x1b")
                # A fast reply can start and finish between two polls. Wait for
                # actual terminal events and always unblock the CLI on timeout.
                if renderer.interrupted.wait(8):
                    pipe_input.send_text("hi there\n")
                    renderer.replied.wait(8)
                pipe_input.send_text("/q\n")

            feeder = threading.Thread(target=send_interrupt_and_quit, daemon=True)
            feeder.start()
            with create_app_session(input=pipe_input, output=DummyOutput()):
                session: PromptSession = PromptSession(
                    key_bindings=_build_cli_key_bindings(client)
                )
                return_code = _serve(
                    client,
                    protocol,
                    bus,
                    orchestrator,
                    renderer,
                    read_line=lambda prompt: session.prompt(prompt),
                    clear_screen=None,
                )
            feeder.join(timeout=2)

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
        rendered_items = repr(renderer.items)
        assert "api key loaded successfully" not in rendered_items
        assert "aiix session started" not in rendered_items
        assert "Type a message and press Enter" not in rendered_items
        assert renderer.saw_interrupted_run(), "Escape did not interrupt the active CLI run"
        print("CLI confirmation continuation: ok")
        print("CLI Escape interrupt binding: ok")
        print("prompt_toolkit read a message and /q quit: ok")
        print("cli prompt test passed")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
