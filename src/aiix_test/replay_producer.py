"""Convert one durable AIIX session into a deterministic replay artifact."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

from aiix.domain.models import AgentRecord, SessionRecord
from aiix_interface.config import REPLAYS_DIRNAME, default_workspace
from aiix.config.session_config import TOPIC_CONTEXT_ENGINE
from aiix.orchestration.session_service import SessionService
from aiix_test.mock_agent import REPLAY_SCHEMA_VERSION, load_replay

REPLAY_CASES_ENV = "AIIX_REPLAY_CASES_DIR"
_TEST_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def default_replay_directory(workspace: Path | str | None = None) -> Path:
    """Return the workspace replay directory, overridable for isolated runs."""

    override = os.getenv(REPLAY_CASES_ENV)
    if override and override.strip():
        return Path(override).expanduser().resolve()
    workspace_root = (
        Path(workspace).expanduser()
        if workspace is not None
        else default_workspace()
    )
    return (workspace_root / REPLAYS_DIRNAME).resolve()


def _recorded_confirmation_decisions(agent: AgentRecord) -> dict[str, str]:
    """Infer approve/reject decisions from durable tool-result messages."""

    decisions: dict[str, str] = {}
    for message in agent.messages:
        if message.kind != "tool_result" or not message.sys.parent_id:
            continue
        try:
            result = json.loads(message.content)
        except (json.JSONDecodeError, TypeError):
            result = {}
        error = str(result.get("error") or "") if isinstance(result, dict) else ""
        decisions[message.sys.parent_id] = (
            "reject" if "reject" in error.lower() else "approve"
        )
    return decisions


def _response(message, confirmation_decisions: Mapping[str, str]) -> dict[str, Any]:
    return {
        "message": message.content,
        "tool_calls": [
            {
                "signature": str(tool_call["sys"]["info_id"]),
                "name": str(tool_call["name"]),
                "arguments": dict(tool_call.get("arguments", {})),
                "confirmation": confirmation_decisions.get(
                    str(tool_call["sys"]["info_id"]),
                    "approve",
                ),
            }
            for tool_call in message.tool_calls
        ],
    }


def _initial_user_message(agent: AgentRecord) -> str:
    return next(
        (
            message.content
            for message in agent.messages
            if message.role == "user"
            and message.origin == "user"
            and message.kind == "message"
        ),
        "",
    )


class ReplayProducer:
    """Build and persist a ``mock_replay_session`` from a session JSON file."""

    @classmethod
    def from_session_file(
        cls,
        session_path: Path | str,
        test_name: str,
    ) -> dict[str, Any]:
        path = Path(session_path).expanduser().resolve()
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("Session file root must be a JSON object.")
        runtime_config: dict[str, Any] = {}
        config_path = path.parents[2] / "config.json"
        if config_path.exists():
            with config_path.open("r", encoding="utf-8") as handle:
                raw_config = json.load(handle)
            core = raw_config.get("core", {}) if isinstance(raw_config, dict) else {}
            if isinstance(core, dict):
                runtime_config = {
                    key: dict(core[key])
                    for key in ("shell", "runtime", "modules")
                    if isinstance(core.get(key), dict)
                }
        return cls.from_session(
            SessionRecord.from_dict(raw),
            test_name,
            runtime_config=runtime_config,
        )

    @classmethod
    def from_session(
        cls,
        session: SessionRecord,
        test_name: str,
        *,
        runtime_config: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        name = cls.validate_test_name(test_name)
        main = session.agents[session.main_runtime_id]
        ordered_agents = sorted(
            session.agents.values(),
            key=lambda agent: (
                agent.runtime_id != session.main_runtime_id,
                agent.created_at,
                agent.runtime_id,
            ),
        )
        area_counts: Counter[str] = Counter()
        actors: list[dict[str, Any]] = []
        for agent in ordered_agents:
            confirmation_decisions = _recorded_confirmation_decisions(agent)
            is_main = agent.runtime_id == session.main_runtime_id
            if is_main:
                actor_id = "main"
                selector = {"role": "main"}
            else:
                area_counts[agent.agent_area] += 1
                actor_id = f"{agent.agent_area}_{area_counts[agent.agent_area]}"
                selector = {
                    "role": "child",
                    "agent_area": agent.agent_area,
                    "initial_message": _initial_user_message(agent),
                    "task_name": agent.task_name,
                }
            actors.append(
                {
                    "actor_id": actor_id,
                    "selector": selector,
                    "responses": [
                        _response(message, confirmation_decisions)
                        for message in agent.messages
                        if message.role == "agent"
                        and message.origin == "agent"
                        and message.kind == "message"
                    ],
                }
            )

        actions = cls._actions(session, main)
        session_config = dict(main.config)
        session_config["model"] = main.model
        artifact = {
            "schema_version": REPLAY_SCHEMA_VERSION,
            "kind": "mock_replay_session",
            "test_name": name,
            "source": {
                "session_id": session.session_id,
                "title": session.title,
                "workspace": session.workspace,
            },
            "session": {
                "title": f"Replay: {name}",
                "config": session_config,
            },
            # A topic-mode recording replays its own transitions rather than
            # re-running classification: `session_config` already carries
            # `engine`, and this is the decision log that reproduces it.
            **(
                {"context_graph": session.main_context_graph().to_dict()}
                if session.main_context_graph() is not None
                and SessionService.session_agent_engine(session) == TOPIC_CONTEXT_ENGINE
                else {}
            ),
            "runtime": dict(runtime_config or {}),
            "actions": actions,
            "actors": actors,
        }
        return load_replay(artifact)

    @staticmethod
    def _actions(session: SessionRecord, main: AgentRecord) -> list[dict[str, Any]]:
        action_rows: list[tuple[str, int, dict[str, Any]]] = []
        sequence = 0
        for message in main.messages:
            if (
                message.role == "user"
                and message.origin == "user"
                and message.kind == "message"
            ):
                action_rows.append(
                    (
                        message.created_at,
                        sequence,
                        {
                            "kind": "message",
                            "content": message.content,
                            "source_info_id": message.sys.info_id,
                        },
                    )
                )
                sequence += 1
        for command in session.command_tool_calls:
            action_rows.append(
                (
                    command.requested_at,
                    sequence,
                    {
                        "kind": "direct_tool",
                        "tool_name": command.tool_name,
                        "arguments": dict(command.arguments),
                        "source_command_call_id": command.command_call_id,
                    },
                )
            )
            sequence += 1
        action_rows.sort(key=lambda item: (item[0], item[1]))

        response_times = [
            message.created_at
            for message in main.messages
            if message.role == "agent"
            and message.origin == "agent"
            and message.kind == "message"
        ]
        actions: list[dict[str, Any]] = []
        for index, (created_at, _sequence, action) in enumerate(action_rows):
            next_time = (
                action_rows[index + 1][0]
                if index + 1 < len(action_rows)
                else None
            )
            wait_count = sum(
                timestamp < next_time if next_time is not None else True
                for timestamp in response_times
            )
            actions.append(
                {
                    **action,
                    "created_at": created_at,
                    "wait_for_main_responses": wait_count,
                }
            )
        return actions

    @staticmethod
    def validate_test_name(test_name: str) -> str:
        name = test_name.strip()
        if not _TEST_NAME.fullmatch(name):
            raise ValueError(
                "Replay test_name must start with an alphanumeric character and use "
                "only letters, numbers, dot, underscore, or hyphen."
            )
        return name

    @classmethod
    def write(
        cls,
        artifact: Mapping[str, Any],
        destination_dir: Path | str | None = None,
    ) -> Path:
        validated = load_replay(artifact)
        test_name = cls.validate_test_name(str(validated.get("test_name") or ""))
        directory = (
            Path(destination_dir).expanduser().resolve()
            if destination_dir is not None
            else default_replay_directory()
        )
        directory.mkdir(parents=True, exist_ok=True)
        destination = (directory / f"{test_name}.json").resolve()
        if destination.parent != directory.resolve():
            raise ValueError("Replay destination escapes the replay directory.")
        temporary = destination.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(validated, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        return destination

    @classmethod
    def produce(
        cls,
        session_path: Path | str,
        test_name: str,
        destination_dir: Path | str | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        artifact = cls.from_session_file(session_path, test_name)
        return cls.write(artifact, destination_dir), artifact
