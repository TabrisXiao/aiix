"""Test GatewayClient.handle_input classification and structured results.

Covers the three input classes and the structured JSON contract:

- plain text          -> conversation dispatched to the orchestration layer (ack)
- `/command`          -> internal command (executed, or UNKNOWN_COMMAND)
- `!command`          -> terminal command run in the local shell
- `//` escape         -> literal message starting with `/`
- every result is an InterfaceResponse with status + message sections
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix_interface import InMemorySecretStore, InterfaceConfig  # noqa: E402
from aiix_interface.config import bundled_config_text  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def _assert_sections(response) -> None:
    payload = response.to_dict()
    for section in ("schema_version", "kind", "input", "status", "message", "data"):
        assert section in payload, f"response JSON missing section: {section}"
    assert "ok" in payload["status"] and "code" in payload["status"]
    assert "role" in payload["message"] and "text" in payload["message"]


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        config = InterfaceConfig.load()
        app = InProcApp(config, secret_store=InMemorySecretStore())
        client = app.client
        app.start()
        try:
            # 1. Internal command: /help lists commands.
            help_response = client.handle_input("/help")
            _assert_sections(help_response)
            assert help_response.kind == "internal_command"
            assert help_response.status["ok"] is True
            assert "/help" in help_response.message["text"]
            print("internal /help: ok")

            # 2. Unknown internal command -> error.
            unknown = client.handle_input("/does-not-exist")
            _assert_sections(unknown)
            assert unknown.kind == "error"
            assert unknown.status["code"] == "UNKNOWN_COMMAND"
            print("unknown command: ok")

            # 3. Terminal command runs in the local shell.
            terminal = client.handle_input("!echo hello-from-shell")
            _assert_sections(terminal)
            assert terminal.kind == "terminal_command"
            assert terminal.status["ok"] is True
            assert terminal.data["return_code"] == 0
            assert "hello-from-shell" in terminal.data["stdout"]
            print("terminal command: ok")

            # 4. Terminal command failure reports a non-zero exit.
            failing = client.handle_input('!python -c "import sys; sys.exit(3)"')
            assert failing.kind == "terminal_command"
            assert failing.status["ok"] is False
            assert failing.data["return_code"] == 3
            print("terminal failure exit code: ok")

            # 5. Internal command directive: /exit asks the frontend to quit.
            exit_response = client.handle_input("/exit")
            assert exit_response.directive == "quit"
            print("exit directive: ok")

            # 6. Plain text is dispatched as a conversation (ack, reply streams later).
            conversation = client.handle_input("what's up?")
            _assert_sections(conversation)
            assert conversation.kind == "conversation"
            assert conversation.data.get("request_id")
            print("conversation dispatch: ok")

            # 7. `//` escape sends a literal message beginning with `/`.
            escaped = client.handle_input("//not-a-command")
            assert escaped.kind == "conversation"
            print("escape to literal message: ok")

            # 8. The frontend prepares the full config.json before the backend starts:
            #    the backend's default `core` plus the frontend's `cli`/`secrets`.
            config_path = Path(temp_dir) / "config.json"
            config_data = json.loads(config_path.read_text(encoding="utf-8"))
            assert isinstance(config_data.get("core", {}).get("agent"), dict), (
                "frontend did not write the backend core section"
            )
            frontend_defaults = json.loads(bundled_config_text())
            assert config_data.get("cli") == frontend_defaults["cli"], "cli not injected"
            assert config_data.get("secrets") == frontend_defaults["secrets"], "secrets not injected"

            # /reinit resets an edited config.json to the factory default (core + cli + secrets).
            config_path.write_text('{"core": {"agent": {"model": "EDITED"}}}', encoding="utf-8")
            reinit = client.handle_input("/reinit")
            assert reinit.kind == "internal_command" and reinit.status["ok"] is True
            reset_data = json.loads(config_path.read_text(encoding="utf-8"))
            assert reset_data["core"]["agent"].get("model") != "EDITED", "core not reset"
            assert reset_data.get("cli") == frontend_defaults["cli"]
            assert reset_data.get("secrets") == frontend_defaults["secrets"]
            print("split config seed + /reinit reset: ok")

            client.drain(timeout=10.0)
            print("interface input test passed")
            return 0
        finally:
            app.stop()


if __name__ == "__main__":
    raise SystemExit(main())
