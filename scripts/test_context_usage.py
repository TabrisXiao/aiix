"""Verify realized context usage: catalog limits, recorded size, live signal, display.

The measured size is the provider-reported prompt size of the main agent's last
model call, so it reflects the context after adapter translation.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import aiix.bootstrap  # noqa: E402,F401  (resolves the runtime import cycle first)
from aiix.config.models import ModelCatalog, ModelCatalogError  # noqa: E402
from aiix.orchestration.ports import InterfaceEndpoint  # noqa: E402
from aiix.runtime.agent import AgentRuntime  # noqa: E402
from aiix.runtime.usage_cost_plugin import UsageSnapshot  # noqa: E402
from aiix_interface import InMemorySecretStore, InterfaceConfig  # noqa: E402
from aiix_interface.context_usage import compact_tokens, context_status_label  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_catalog() -> None:
    bundled = json.loads(
        (REPO_ROOT / "src" / "aiix" / "config" / "default_config.json").read_text("utf-8")
    )["core"]["models"]
    catalog = ModelCatalog(bundled)
    missing = [name for name in catalog.names() if catalog.context_window(name) is None]
    check(not missing, f"bundled models without a context window: {missing}")
    check(catalog.context_window("claude-opus-5-5") == 1_000_000, "claude window")
    check(catalog.context_window("unknown-model") is None, "unknown model window")
    check(
        ModelCatalog({"m": {"adapter_type": "anthropic", "credential_name": "k"}})
        .context_window("m") is None,
        "a window must stay optional",
    )
    for bad in (0, -5, "1000", True):
        try:
            ModelCatalog(
                {"m": {"adapter_type": "anthropic", "credential_name": "k", "context_window": bad}}
            )
        except ModelCatalogError:
            continue
        raise AssertionError(f"context_window {bad!r} was accepted")
    print("catalog context windows: ok")


@dataclass
class FakeAgent:
    metadata: dict[str, object] = field(default_factory=dict)


class FakeSessionService:
    def __init__(self) -> None:
        self.agent = FakeAgent()

    def get_agent(self, session_id: str, runtime_id: str) -> FakeAgent:
        return self.agent

    def update_agent_metadata(self, *, session_id, runtime_id, metadata, merge) -> FakeAgent:
        self.agent = FakeAgent(metadata=dict(metadata))
        return self.agent


def snapshot(model: str, input_tokens: int) -> UsageSnapshot:
    return UsageSnapshot(
        provider="anthropic",
        model=model,
        input_tokens=input_tokens,
        cached_input_tokens=0,
        output_tokens=10,
        total_tokens=input_tokens + 10,
        estimated_cost_usd=0.0,
        pricing_source="test",
    )


def test_recorded_status() -> None:
    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime._session_service = FakeSessionService()
    runtime._model_catalog = ModelCatalog(
        {"big": {"adapter_type": "anthropic", "credential_name": "k", "context_window": 200_000}}
    )

    def record(snapshots, starts_round=True):
        return runtime._update_conversation_status(
            session_id="sess",
            runtime_id="agent",
            run_status="completed",
            session_config={"model": "big"},
            usage_snapshots=snapshots,
            starts_round=starts_round,
        )["conversation_status"]

    # The last call's prompt is the realized context, not the round's sum.
    status = record([snapshot("big", 40_000), snapshot("big", 52_000)])
    check(status["context_tokens"] == 52_000, f"last call size: {status}")
    check(status["context_window_tokens"] == 200_000, f"window: {status}")
    # A run that made no model call keeps the last measurement.
    status = record([], starts_round=False)
    check(status["context_tokens"] == 52_000, f"kept size: {status}")
    check(status["context_window_tokens"] == 200_000, f"kept window: {status}")
    # A model the catalog does not size still reports its usage.
    status = record([snapshot("unsized", 9_000)])
    check(status["context_tokens"] == 9_000, f"unsized size: {status}")
    check(status["context_window_tokens"] is None, f"unsized window: {status}")
    print("recorded context status: ok")


def test_formatter() -> None:
    check(compact_tokens(850) == "850", compact_tokens(850))
    check(compact_tokens(12_345) == "12.3k", compact_tokens(12_345))
    check(compact_tokens(450_000) == "450k", compact_tokens(450_000))
    check(compact_tokens(1_050_000) == "1.05M", compact_tokens(1_050_000))
    check(compact_tokens(1_000_000) == "1M", compact_tokens(1_000_000))
    check(context_status_label(None, 1_000_000) == "", "unmeasured context shows nothing")
    check(
        context_status_label(450_000, 1_000_000) == "ctx 45% (450k used, 550k left)",
        context_status_label(450_000, 1_000_000),
    )
    check(
        context_status_label(12_000, 1_000_000) == "ctx 1.2% (12k used, 988k left)",
        context_status_label(12_000, 1_000_000),
    )
    check(context_status_label(9_000, None) == "ctx 9k used", "no window")
    check(
        context_status_label(1_200_000, 1_000_000).endswith("(1.2M used, 0 left)"),
        "an over-full context reports nothing left",
    )
    print("context label formatting: ok")


def test_live_and_status_command() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        config = InterfaceConfig.load()
        app = InProcApp(config, secret_store=InMemorySecretStore())
        app.start()
        try:
            before = app.protocol.handle_input("/status")
            check("context: not measured yet" in before.message["text"], before.message["text"])
            app.protocol.handle_input("hello there")
            check(
                app.wait_for_type(InterfaceEndpoint.PortDataType.RUN_RESPONSE),
                f"no run response; saw {app.types()}",
            )
            done = [
                event
                for event in app.events
                if event.data_type is InterfaceEndpoint.PortDataType.AGENT_INFERENCE
                and event.payload.phase == "done"
            ]
            check(done, "no inference done signal")
            live = done[-1].payload
            check(isinstance(live.context_tokens, int) and live.context_tokens > 0, f"{live}")
            check(isinstance(live.context_window, int) and live.context_window > 0, f"{live}")
            check(
                app.wait_for(
                    lambda _event: app.client.conversation_status.get("context_tokens")
                    == live.context_tokens
                ),
                f"client status not updated: {app.client.conversation_status}",
            )
            after = app.protocol.handle_input("/status")
            check("context: " in after.message["text"], after.message["text"])
            check("% (" in after.message["text"], after.message["text"])
            check(after.data["context_tokens"] == live.context_tokens, f"{after.data}")
            print("live context signal and /status: ok")
        finally:
            app.stop()


def main() -> int:
    test_catalog()
    test_recorded_status()
    test_formatter()
    test_live_and_status_command()
    print("context usage test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
