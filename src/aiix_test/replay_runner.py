"""Run a mock replay session through the real in-process orchestrator."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from aiix.bootstrap import build_orchestrator
from aiix.orchestration.ports import InterfaceEndpoint, PortPackage
from aiix_interface.config import InterfaceConfig
from aiix_interface.gateway_client import GatewayClient
from aiix_interface.secrets import InMemorySecretStore
from aiix_test.mock_agent import MockAgent, load_replay


@dataclass(slots=True)
class ReplayResult:
    """Return the durable replay session identity and observed frontend packages."""

    session_id: str
    workspace: Path
    events: tuple[PortPackage, ...]


class ReplayRunner:
    """Feed recorded frontend actions through an orchestrator using ``MockAgent``."""

    def __init__(self, replay: Path | str | Mapping[str, Any]) -> None:
        self.replay = load_replay(replay)
        self.mock_agent = MockAgent(self.replay)
        self.mock_agent.enable_checkpoints()
        self._confirmation_modes = self._read_confirmation_modes()

    def _read_confirmation_modes(self) -> dict[str, str]:
        """Index recorded or manual confirmation modes by tool signature."""

        modes: dict[str, str] = {}
        for actor in self.replay.get("actors", []):
            if not isinstance(actor, dict):
                continue
            for response in actor.get("responses", []):
                if not isinstance(response, dict):
                    continue
                for call in response.get("tool_calls", []):
                    if not isinstance(call, dict):
                        continue
                    signature = str(call.get("signature") or "")
                    mode = str(call.get("confirmation") or "approve")
                    if signature and mode in {"approve", "reject", "manual"}:
                        modes[signature] = mode
        return modes

    @property
    def has_manual_confirmations(self) -> bool:
        """Report whether this replay intentionally pauses for frontend input."""

        return "manual" in self._confirmation_modes.values()

    def requires_manual_confirmation(self, signature: str) -> bool:
        """Report whether one tool request must be answered by the replay user."""

        return self._confirmation_modes.get(signature) == "manual"

    @property
    def actions(self) -> tuple[dict[str, Any], ...]:
        """Return the validated frontend-action script in replay order."""

        actions = self.replay.get("actions", [])
        if not isinstance(actions, list) or not all(
            isinstance(action, dict) for action in actions
        ):
            raise ValueError("Replay actions must be an array of objects.")
        return tuple(actions)

    @property
    def agent_workspace(self) -> Path:
        """Return the source workspace in which recorded tools should execute."""

        return Path(
            str(self.replay.get("source", {}).get("workspace") or Path.cwd())
        ).expanduser().resolve()

    def main_checkpoint_closes_turn(self, count: int) -> bool:
        """Report whether a cumulative main checkpoint ends with a final response."""

        main = next(
            (
                actor
                for actor in self.replay.get("actors", [])
                if isinstance(actor, dict)
                and isinstance(actor.get("selector"), dict)
                and actor["selector"].get("role") == "main"
            ),
            None,
        )
        responses = main.get("responses") if isinstance(main, dict) else None
        if not isinstance(responses, list) or count <= 0 or count > len(responses):
            return False
        response = responses[count - 1]
        if not isinstance(response, dict):
            return False
        tool_calls = response.get("tool_calls", [])
        return isinstance(tool_calls, list) and not tool_calls

    def prepare_config(self, workspace: Path | str) -> InterfaceConfig:
        """Create an isolated interface/backend configuration for this replay."""

        config = InterfaceConfig.default(workspace=Path(workspace).expanduser().resolve())
        config.use_credential_store = False
        config.session_title = str(
            self.replay.get("session", {}).get("title") or "Mock replay"
        )
        raw_session_config = self.replay.get("session", {}).get("config", {})
        config.session_config = (
            dict(raw_session_config) if isinstance(raw_session_config, dict) else {}
        )
        config.ensure_workspace()
        replay_runtime = self.replay.get("runtime", {})
        if isinstance(replay_runtime, dict) and replay_runtime:
            config_payload = json.loads(config.config_path.read_text(encoding="utf-8"))
            core = config_payload.setdefault("core", {})
            for key in ("shell", "runtime", "modules"):
                values = replay_runtime.get(key)
                if isinstance(values, dict):
                    current = core.setdefault(key, {})
                    if isinstance(current, dict):
                        current.update(values)
            config.config_path.write_text(
                json.dumps(config_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        return config

    def submit_action(
        self,
        client: GatewayClient,
        action: Mapping[str, Any],
        *,
        agent_workspace: Path | None = None,
    ) -> int:
        """Send one recorded frontend action and admit its response checkpoint."""

        workspace = agent_workspace or self.agent_workspace
        kind = str(action.get("kind") or "")
        if kind == "message":
            client.send_message(str(action.get("content") or ""))
        elif kind == "direct_tool":
            arguments = action.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("Replay direct-tool arguments must be an object.")
            client.call_tool(
                str(action.get("tool_name") or ""),
                self._resolve_workspace_tokens(arguments, workspace),
            )
        else:
            raise ValueError(f"Unsupported replay action kind: {kind}")
        target = int(action.get("wait_for_main_responses", 0))
        self.mock_agent.allow_responses("main", target)
        return target

    def run(
        self,
        workspace: Path | str,
        *,
        agent_workspace: Path | str | None = None,
        timeout: float = 30.0,
    ) -> ReplayResult:
        """Run one fully automatic replay without a visual frontend."""

        if self.has_manual_confirmations:
            raise ValueError(
                "Manual-confirmation replays require the interactive TUI replay path."
            )
        replay_workspace = Path(workspace).expanduser().resolve()
        working_workspace = (
            Path(agent_workspace).expanduser().resolve()
            if agent_workspace is not None
            else self.agent_workspace
        )
        config = self.prepare_config(replay_workspace)

        orchestrator, bus = build_orchestrator(model_gateway=self.mock_agent)
        client = GatewayClient(
            config,
            bus,
            secret_store=InMemorySecretStore(),
            core_tool_service=orchestrator,
        )
        loop = threading.Thread(
            target=orchestrator.run_forever,
            name="aiix-mock-replay-orchestrator",
            daemon=True,
        )
        events: list[PortPackage] = []
        deadline = time.monotonic() + timeout
        loop.start()
        try:
            client.attach()
            client.init_workspace()
            client.check_status()
            session_id = client.create_session(workspace=str(working_workspace))

            for raw_action in self.actions:
                target = self.submit_action(
                    client,
                    raw_action,
                    agent_workspace=working_workspace,
                )
                self._wait_until(
                    lambda: self.mock_agent.consumed_count("main") >= target,
                    client,
                    events,
                    deadline,
                    f"main response {target}",
                )
                if self.main_checkpoint_closes_turn(target):
                    self._wait_until(
                        lambda: (
                            not client.has_active_work()
                            and not orchestrator.has_active_run(session_id)
                        ),
                        client,
                        events,
                        deadline,
                        f"turn completion at main response {target}",
                    )

            self._wait_until(
                lambda: not any(self.mock_agent.remaining().values()),
                client,
                events,
                deadline,
                "all scripted model responses",
            )
            self._wait_until(
                lambda: (
                    not client.has_active_work()
                    and not orchestrator.has_active_run(session_id)
                ),
                client,
                events,
                deadline,
                "frontend and agent completion",
            )
            self._drain_available(client, events)
            self.mock_agent.assert_consumed()
            return ReplayResult(
                session_id=session_id,
                workspace=replay_workspace,
                events=tuple(events),
            )
        finally:
            self.mock_agent.stop()
            bus.close_input()
            loop.join(timeout=5.0)

    @staticmethod
    def _resolve_workspace_tokens(
        value: Any,
        workspace: Path,
    ) -> Any:
        if value == "${REPLAY_WORKSPACE}":
            return str(workspace)
        if isinstance(value, dict):
            return {
                key: ReplayRunner._resolve_workspace_tokens(item, workspace)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                ReplayRunner._resolve_workspace_tokens(item, workspace)
                for item in value
            ]
        return value

    def _note_event(
        self,
        client: GatewayClient,
        events: list[PortPackage],
        item: PortPackage,
    ) -> None:
        """Record one package and reproduce a recorded confirmation decision."""

        client.note_output(item)
        events.append(item)
        self.apply_recorded_confirmation(client, item)

    def apply_recorded_confirmation(
        self,
        client: GatewayClient,
        item: PortPackage,
    ) -> bool:
        """Answer a confirmation signal and report whether one was sent."""

        if item.data_type is not InterfaceEndpoint.PortDataType.TOOL_CALL_REQUESTED:
            return False
        payload = item.data.get("payload")
        if not bool(getattr(payload, "requires_confirmation", False)):
            return False
        signature = str(getattr(payload, "signature", ""))
        if self.requires_manual_confirmation(signature):
            return False
        client.confirm_tool(
            signature,
            self._confirmation_modes.get(signature, "approve"),
        )
        return True

    def _drain_available(
        self,
        client: GatewayClient,
        events: list[PortPackage],
    ) -> None:
        while True:
            item = client.inbox.poll(timeout=0)
            if item is None:
                return
            if isinstance(item, PortPackage):
                self._note_event(client, events, item)

    def _wait_until(
        self,
        predicate,
        client: GatewayClient,
        events: list[PortPackage],
        deadline: float,
        description: str,
    ) -> None:
        while time.monotonic() < deadline:
            item = client.inbox.poll(timeout=min(0.05, deadline - time.monotonic()))
            if isinstance(item, PortPackage):
                self._note_event(client, events, item)
            if predicate():
                return
        raise TimeoutError(f"Timed out waiting for replay {description}.")
