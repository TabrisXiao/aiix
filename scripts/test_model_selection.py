"""Exercise model catalog validation and the CLI's two-step /model flow."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.event_contract import (
    Event,
    EventType,
    SessionConfigUpdate,
    Source,
)
from aiix_interface import EventBus, GatewayClient, InterfaceConfig, InterfaceProtocol
from aiix_interface.secrets import InMemorySecretStore


def main() -> int:
    """Run the model-selection checks."""

    old_backend = os.environ.get("AIIX_MODEL_BACKEND")
    os.environ["AIIX_MODEL_BACKEND"] = "mock"
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            workspace.joinpath("config.json").write_text(
                json.dumps(
                    {
                        "core": {
                            "stream_activity": False,
                            "agent": {
                                "model": "gpt-4.1-mini",
                                "agent_category": "general_assistant",
                                "instruction_names": ["core_identity", "reasoning_loop"],
                                "user_system_prompt": "",
                                "enable_session_memory": True,
                                "enable_user_profile_memory": False,
                                "enable_long_term_memory": False,
                                "max_iterations": 8,
                            },
                            "models": {
                                "gpt-4.1-mini": {
                                    "adapter_type": "openai",
                                    "credential_name": "openai_api_key",
                                },
                                "gpt-4.4": {
                                    "adapter_type": "openai",
                                    "credential_name": "openai_api_key",
                                },
                            },
                        },
                        "cli": {"develop_mode": False},
                        "secrets": {},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            config = InterfaceConfig.load(workspace=workspace)
            bus = EventBus()
            orchestrator, _ = build_orchestrator(bus=bus)
            thread = threading.Thread(target=orchestrator.run_forever, daemon=True)
            thread.start()
            client = GatewayClient(config, bus, secret_store=InMemorySecretStore())
            protocol = InterfaceProtocol(client)

            client.init_workspace()
            client.check_status()
            client.create_session()

            listed = protocol.handle_input("/model")
            assert listed.status["ok"] is True
            assert listed.data["models"] == [
                "gpt-4.1-mini",
                "claude-sonnet-4-6",
                "gpt-4.4",
            ]
            assert listed.data["current"] == "gpt-4.1-mini"

            selected = protocol.handle_input("2")
            assert selected.status["ok"] is True
            assert selected.data["model"] == "claude-sonnet-4-6"
            assert selected.data["adapter_type"] == "anthropic"
            assert selected.data["credential_name"] == "claude_api_key"
            saved_config = json.loads(
                workspace.joinpath("config.json").read_text(encoding="utf-8")
            )
            assert saved_config["core"]["agent"]["model"] == "claude-sonnet-4-6"
            assert saved_config["core"]["models"]["gpt-4.4"]["adapter_type"] == "openai"
            reloaded = InterfaceConfig.load(workspace=workspace)
            assert reloaded.current_model == "claude-sonnet-4-6"
            assert reloaded.credential_name == "claude_api_key"

            deadline = time.monotonic() + 2
            update_seen = False
            while time.monotonic() < deadline:
                item = bus.poll_output(timeout=0.05)
                if isinstance(item, Event) and item.type is EventType.SESSION_UPDATED:
                    update_seen = True
                    break
            assert update_seen, "orchestrator did not confirm the model update"
            assert (
                orchestrator.context.session_service.get_session_config(client.session_id)["model"]
                == "claude-sonnet-4-6"
            )

            bus.put_input(
                Event(
                    type=EventType.SESSION_CONFIG_UPDATE,
                    source=Source.FRONTEND,
                    payload=SessionConfigUpdate(session_config={"model": "missing-model"}),
                    request_id="req_bad_model",
                    session_id=client.session_id,
                )
            )
            deadline = time.monotonic() + 2
            model_error = None
            while time.monotonic() < deadline:
                item = bus.poll_output(timeout=0.05)
                if (
                    isinstance(item, Event)
                    and item.type is EventType.ERROR
                    and item.request_id == "req_bad_model"
                ):
                    model_error = item
                    break
            assert model_error is not None, "missing model did not produce an EventBus error"
            assert "not configured" in model_error.payload.message

            units = orchestrator.context.unit_statuses()
            assert all(status["status"] == "Good" for status in units.values())

            bus.close_input()
            thread.join(timeout=3)
            assert orchestrator.check_status().status.value == "None"
            print("model catalog + /model selection: ok")
    finally:
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
