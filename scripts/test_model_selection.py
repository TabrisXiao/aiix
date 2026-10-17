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
    SessionConfigUpdate,
    Source,
    build_workflow_package,
)
from aiix.orchestration.ports import (
    InterfaceEndpoint,
    OrchestratorEndpoint,
    PortPackage,
)
from aiix.runtime.usage_cost_plugin import OpenAIUsageCostPlugin
from aiix_interface import EventBus, GatewayClient, InterfaceConfig, InterfaceProtocol
from aiix_interface.secrets import InMemorySecretStore


def _wait_for_backend_model(inbox, orchestrator, session_id: str, expected: str) -> None:
    """Wait until one asynchronous model update is durably applied."""

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        item = inbox.poll(timeout=0.05)
        if (
            isinstance(item, PortPackage)
            and item.data_type is InterfaceEndpoint.PortDataType.SESSION_UPDATED
            and item.session_id == session_id
        ):
            current = orchestrator.context.session_service.get_session_config(
                session_id
            )["model"]
            if current == expected:
                return
    raise AssertionError(f"orchestrator did not apply model update '{expected}'")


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
                                "agent_area": "general",
                                "instruction_prompt": "",
                                "enable_session_memory": True,
                                "enable_user_profile_memory": False,
                                "enable_long_term_memory": False,
                                "max_iterations": 8,
                            },
                            "models": {
                                "gpt-4.1-mini": {
                                    "adapter_type": "openai_chat_completion",
                                    "credential_name": "openai_api_key",
                                },
                                "gpt-4.4": {
                                    "adapter_type": "openai_chat_completion",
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
            client = GatewayClient(
                config,
                bus,
                secret_store=InMemorySecretStore(),
                core_tool_service=orchestrator,
            )
            protocol = InterfaceProtocol(client)

            # A port of its own first: replies have nowhere else to go.
            client.attach()
            client.init_workspace()
            client.create_session()

            listed = protocol.handle_input("/model")
            assert listed.status["ok"] is True
            assert listed.data["models"] == [
                "gpt-4.1-mini",
                "gpt-5.6-luna",
                "gpt-5.6-sol",
                "gpt-6.1-sol",
                "gpt-6-sol",
                "gpt-6-luna",
                "claude-sonnet-4-6",
                "claude-opus-5-5",
                "claude-sonnet-5-5",
                "claude-haiku-5-5",
                "claude-fable-5-1",
                "gpt-4.4",
            ]
            assert listed.data["current"] == "gpt-4.1-mini"

            selected = protocol.handle_input("2")
            assert selected.status["ok"] is True
            assert selected.data["model"] == "gpt-5.6-luna"
            assert selected.data["adapter_type"] == "openai_response"
            assert selected.data["credential_name"] == "openai_api_key"
            _wait_for_backend_model(
                client.inbox,
                orchestrator,
                client.session_id,
                "gpt-5.6-luna",
            )

            selected = protocol.handle_input("/model gpt-5.6-sol")
            assert selected.status["ok"] is True
            assert selected.data["model"] == "gpt-5.6-sol"
            assert selected.data["adapter_type"] == "openai_response"
            assert selected.data["credential_name"] == "openai_api_key"
            _wait_for_backend_model(
                client.inbox,
                orchestrator,
                client.session_id,
                "gpt-5.6-sol",
            )

            selected = protocol.handle_input("/model claude-sonnet-4-6")
            assert selected.status["ok"] is True
            assert selected.data["model"] == "claude-sonnet-4-6"
            assert selected.data["adapter_type"] == "anthropic"
            assert selected.data["credential_name"] == "claude_api_key"
            _wait_for_backend_model(
                client.inbox,
                orchestrator,
                client.session_id,
                "claude-sonnet-4-6",
            )
            saved_config = json.loads(
                workspace.joinpath("config.json").read_text(encoding="utf-8")
            )
            assert saved_config["core"]["agent"]["model"] == "claude-sonnet-4-6"
            assert (
                saved_config["core"]["models"]["gpt-4.4"]["adapter_type"]
                == "openai_chat_completion"
            )
            reloaded = InterfaceConfig.load(workspace=workspace)
            assert reloaded.current_model == "claude-sonnet-4-6"
            assert reloaded.credential_name == "claude_api_key"

            assert (
                orchestrator.context.session_service.get_session_config(client.session_id)["model"]
                == "claude-sonnet-4-6"
            )

            bus.put_input(
                build_workflow_package(
                    OrchestratorEndpoint.PortDataType.SESSION_CONFIG_UPDATE,
                    SessionConfigUpdate(session_config={"model": "missing-model"}),
                    source=Source.FRONTEND,
                    signature="sig_bad_model",
                    session_id=client.session_id,
                )
            )
            deadline = time.monotonic() + 2
            model_error = None
            while time.monotonic() < deadline:
                item = client.inbox.poll(timeout=0.05)
                if (
                    isinstance(item, PortPackage)
                    and item.data_type is InterfaceEndpoint.PortDataType.ERROR
                    and item.signature == "sig_bad_model"
                ):
                    model_error = item
                    break
            assert model_error is not None, "missing model did not produce an EventBus error"
            assert "not configured" in model_error.payload.message

            summary = orchestrator._orchestrator_status()  # noqa: SLF001
            assert summary.status in {"idle", "active"}, summary
            assert all(runtime.status != "error" for runtime in summary.runtimes)

            luna_usage = OpenAIUsageCostPlugin().build_usage_snapshot(
                "gpt-5.6-luna",
                {
                    "prompt_tokens": 1_000_000,
                    "completion_tokens": 100_000,
                    "total_tokens": 1_100_000,
                    "prompt_tokens_details": {"cached_tokens": 200_000},
                },
            )
            assert luna_usage is not None
            assert abs(luna_usage.estimated_cost_usd - 0.284) < 1e-12

            sol_usage = OpenAIUsageCostPlugin().build_usage_snapshot(
                "gpt-5.6-sol",
                {
                    "input_tokens": 1_000_000,
                    "output_tokens": 100_000,
                    "total_tokens": 1_100_000,
                    "input_tokens_details": {"cached_tokens": 200_000},
                },
            )
            assert sol_usage is not None
            assert abs(sol_usage.estimated_cost_usd - 7.1) < 1e-12

            bus.close_input()
            thread.join(timeout=3)
            assert not orchestrator.started
            print("model catalog + /model selection: ok")
    finally:
        if old_backend is None:
            os.environ.pop("AIIX_MODEL_BACKEND", None)
        else:
            os.environ["AIIX_MODEL_BACKEND"] = old_backend
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
