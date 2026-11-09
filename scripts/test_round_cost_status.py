"""Verify per-round cost resets on user input and accumulates across inbox-only runs."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

import aiix.bootstrap  # noqa: E402,F401  (resolves the runtime import cycle first)
from aiix.runtime.agent import AgentRuntime  # noqa: E402
from aiix.runtime.usage_cost_plugin import UsageSnapshot  # noqa: E402


@dataclass
class FakeAgent:
    """Hold the one metadata map the status writer reads and replaces."""

    metadata: dict[str, object] = field(default_factory=dict)


class FakeSessionService:
    """Store one agent record's metadata in memory."""

    def __init__(self) -> None:
        self.agent = FakeAgent()

    def get_agent(self, session_id: str, runtime_id: str) -> FakeAgent:
        return self.agent

    def update_agent_metadata(self, *, session_id, runtime_id, metadata, merge) -> FakeAgent:
        self.agent = FakeAgent(metadata=dict(metadata))
        return self.agent


def snapshot(cost: float, tokens: int) -> UsageSnapshot:
    """Build one deterministic usage snapshot."""

    return UsageSnapshot(
        provider="anthropic",
        model="claude-sonnet-5-5",
        input_tokens=tokens,
        cached_input_tokens=0,
        output_tokens=0,
        total_tokens=tokens,
        estimated_cost_usd=cost,
        pricing_source="test",
    )


def record(runtime: AgentRuntime, snapshots: list[UsageSnapshot], starts_round: bool) -> dict:
    """Write one run's usage and return the resulting conversation status."""

    metadata = runtime._update_conversation_status(
        session_id="sess",
        runtime_id="agent",
        run_status="completed",
        session_config={"model": "claude-sonnet-5-5"},
        usage_snapshots=snapshots,
        starts_round=starts_round,
    )
    return metadata["conversation_status"]


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def main() -> int:
    runtime = AgentRuntime.__new__(AgentRuntime)
    runtime._session_service = FakeSessionService()
    runtime._model_catalog = None

    first = record(runtime, [snapshot(0.01, 100), snapshot(0.02, 200)], starts_round=True)
    expect(abs(first["last_round_estimated_cost_usd"] - 0.03) < 1e-9, f"first round: {first}")
    expect(first["last_round_tokens"] == 300, f"first round tokens: {first}")
    expect(abs(first["total_estimated_cost_usd"] - 0.03) < 1e-9, f"first total: {first}")

    # A new user input opens a fresh round while the session total keeps growing.
    second = record(runtime, [snapshot(0.05, 50)], starts_round=True)
    expect(abs(second["last_round_estimated_cost_usd"] - 0.05) < 1e-9, f"second round: {second}")
    expect(second["last_round_tokens"] == 50, f"second round tokens: {second}")
    expect(abs(second["total_estimated_cost_usd"] - 0.08) < 1e-9, f"second total: {second}")

    # An inbox-only continuation (a child or job reporting back) stays in that round.
    resumed = record(runtime, [snapshot(0.04, 40)], starts_round=False)
    expect(abs(resumed["last_round_estimated_cost_usd"] - 0.09) < 1e-9, f"resumed round: {resumed}")
    expect(resumed["last_round_tokens"] == 90, f"resumed round tokens: {resumed}")
    expect(abs(resumed["total_estimated_cost_usd"] - 0.12) < 1e-9, f"resumed total: {resumed}")

    # A drain-only run that spends nothing leaves the round figure unchanged.
    idle = record(runtime, [], starts_round=False)
    expect(abs(idle["last_round_estimated_cost_usd"] - 0.09) < 1e-9, f"idle round: {idle}")

    print("round cost status test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
