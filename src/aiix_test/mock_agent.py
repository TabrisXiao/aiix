"""Scripted model gateway used by local AIIX workflow replays."""

from __future__ import annotations

import json
import re
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping

from aiix.domain.context_snapshot import ContextSnapshot
from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall
from aiix.runtime.topic_replay import TopicReplayScript
from aiix.unit import AiixUnit

REPLAY_SCHEMA_VERSION = 1
_WORKFLOW_ID_INSTRUCTION = re.compile(r"workflow '([^']+)'")
_WORKFLOW_ATTEMPT_INSTRUCTION = re.compile(r"^Attempt ID:\s*(\S+)\s*$", re.MULTILINE)


def load_replay(source: Path | str | Mapping[str, Any]) -> dict[str, Any]:
    """Load and minimally validate one mock replay session."""

    if isinstance(source, Mapping):
        payload = deepcopy(dict(source))
    else:
        path = Path(source).expanduser().resolve()
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("Replay root must be a JSON object.")
    if int(payload.get("schema_version", 0)) != REPLAY_SCHEMA_VERSION:
        raise ValueError("Unsupported mock replay session schema version.")
    if payload.get("kind") != "mock_replay_session":
        raise ValueError("Replay kind must be 'mock_replay_session'.")
    actors = payload.get("actors")
    if not isinstance(actors, list) or not actors:
        raise ValueError("Replay must contain at least one actor script.")
    if sum(
        1
        for actor in actors
        if isinstance(actor, dict)
        and isinstance(actor.get("selector"), dict)
        and actor["selector"].get("role") == "main"
    ) != 1:
        raise ValueError("Replay must contain exactly one main actor.")
    return payload


class MockAgent(AiixUnit):
    """Repeat recorded JSON model responses through the normal agent runtime.

    A response containing only ``message`` becomes an ordinary model message. A
    response containing ``tool_calls`` returns real ``RequestedToolCall`` objects;
    AgentRuntime then dispatches them through its normal tool gateway and addressed
    ShellExecutionRuntime. This gateway never fabricates tool results.
    """

    def __init__(self, replay: Path | str | Mapping[str, Any]) -> None:
        super().__init__()
        self.replay = load_replay(replay)
        self._actors = {
            str(actor["actor_id"]): actor
            for actor in self.replay["actors"]
            if isinstance(actor, dict) and actor.get("actor_id")
        }
        if len(self._actors) != len(self.replay["actors"]):
            raise ValueError("Every replay actor requires a unique actor_id.")
        self._indices = {actor_id: 0 for actor_id in self._actors}
        self._runtime_bindings: dict[str, str] = {}
        self._actor_bindings: dict[str, str] = {}
        self._lock = threading.RLock()
        self._checkpoint = threading.Condition(self._lock)
        self._response_limits: dict[str, int] | None = None
        self._checkpoint_stopped = False
        self._topic_script = TopicReplayScript(self.replay.get("context_graph"))
        self.start()

    # Replay only the recorded inputs. Do not search a live memory store.
    replaying_inputs = True

    def enable_checkpoints(self) -> None:
        """Hold main-agent inference until the runner admits each checkpoint."""

        with self._checkpoint:
            self._response_limits = {"main": 0}

    def allow_responses(self, actor_id: str, count: int) -> None:
        """Allow one actor to consume responses through a cumulative count."""

        with self._checkpoint:
            if self._response_limits is None:
                return
            current = self._response_limits.get(actor_id, 0)
            self._response_limits[actor_id] = max(current, int(count))
            self._checkpoint.notify_all()

    def _on_stop(self) -> None:
        """Release any inference blocked at a replay checkpoint."""

        with self._checkpoint:
            self._checkpoint_stopped = True
            self._checkpoint.notify_all()

    @staticmethod
    def response_from_json(payload: Mapping[str, Any]) -> ModelResponse:
        """Convert one JSON response step into a provider-neutral response."""

        message = payload.get("message", "")
        if not isinstance(message, str):
            raise ValueError("Mock-agent response message must be a string.")
        raw_calls = payload.get("tool_calls", [])
        if not isinstance(raw_calls, list):
            raise ValueError("Mock-agent tool_calls must be an array.")
        calls: list[RequestedToolCall] = []
        for raw_call in raw_calls:
            if not isinstance(raw_call, Mapping):
                raise ValueError("Every mock-agent tool call must be an object.")
            signature = str(raw_call.get("signature") or "").strip()
            name = str(raw_call.get("name") or "").strip()
            arguments = raw_call.get("arguments", {})
            if not signature or not name or not isinstance(arguments, Mapping):
                raise ValueError(
                    "Mock-agent tool calls require signature, name, and object arguments."
                )
            calls.append(
                RequestedToolCall(
                    id=signature,
                    name=name,
                    arguments=deepcopy(dict(arguments)),
                    execution_signature=signature,
                )
            )
        return ModelResponse(content=message, tool_calls=calls)

    def complete_for_session(
        self,
        session_config: Mapping[str, Any],
        messages: list[Any],
        tools: list[Any],
        system_prompt: str | None = None,
    ) -> ModelResponse:
        """Serve one internal stage-1/fold call from the recorded topic graph.

        The agent loop never reaches this method; only the internal topic stages
        do. Answering them from `context_graph.decisions` is what keeps a topic-mode
        replay deterministic without a per-turn script (§11.6). Anything else that
        arrives here is a stage this replay did not record, and it is refused
        rather than answered with a fabricated payload.
        """

        _ = (session_config, tools)
        stage = self._topic_script.stage_for(system_prompt)
        if stage is None or not self._topic_script.enabled:
            raise ValueError(
                "The replay gateway has no recorded answer for this internal call."
            )
        user_prompt = ""
        for message in messages:
            content = getattr(message, "content", None)
            if isinstance(content, str):
                user_prompt = content
        with self._lock:
            return ModelResponse(content=self._topic_script.respond(stage, user_prompt))

    def complete_context(self, context: ContextSnapshot) -> ModelResponse:
        """Return the next response for the runtime bound to this context."""

        with self._lock:
            actor_id = self._resolve_actor(context)
            actor = self._actors[actor_id]
            responses = actor.get("responses")
            if not isinstance(responses, list):
                raise ValueError(f"Replay actor has no response script: {actor_id}")
            index = self._indices[actor_id]
            while (
                self._response_limits is not None
                and actor_id in self._response_limits
                and index >= self._response_limits[actor_id]
                and not self._checkpoint_stopped
            ):
                self._checkpoint.wait()
                index = self._indices[actor_id]
            if self._checkpoint_stopped:
                raise RuntimeError("Mock replay stopped at a response checkpoint.")
            if index >= len(responses):
                raise RuntimeError(
                    f"Mock replay actor '{actor_id}' received an unexpected model call."
                )
            response = responses[index]
            if not isinstance(response, Mapping):
                raise ValueError(f"Replay response {actor_id}[{index}] is not an object.")
            self._indices[actor_id] = index + 1

        available_tools = {tool.name for tool in context.tools}
        parsed = self.response_from_json(
            self._resolve_workflow_identifiers(response, context)
        )
        unavailable = {call.name for call in parsed.tool_calls} - available_tools
        if unavailable:
            raise RuntimeError(
                f"Replay actor '{actor_id}' requested unavailable tools: "
                + ", ".join(sorted(unavailable))
            )
        return parsed

    @classmethod
    def _resolve_workflow_identifiers(
        cls,
        response: Mapping[str, Any],
        context: ContextSnapshot,
    ) -> dict[str, Any]:
        """Rebind runtime-generated workflow IDs in scripted tool arguments."""

        resolved = deepcopy(dict(response))
        workflow_id = ""
        attempt_id = ""
        for message in context.messages:
            if message.kind == "tool_result":
                try:
                    payload = json.loads(message.content)
                except (TypeError, ValueError):
                    payload = None
                candidate = cls._find_string_field(payload, "workflow_id")
                if candidate:
                    workflow_id = candidate
            if message.origin == "workflow":
                workflow_match = _WORKFLOW_ID_INSTRUCTION.search(message.content)
                if workflow_match:
                    workflow_id = workflow_match.group(1)
                attempt_match = _WORKFLOW_ATTEMPT_INSTRUCTION.search(message.content)
                if attempt_match:
                    attempt_id = attempt_match.group(1)

        raw_calls = resolved.get("tool_calls")
        if not isinstance(raw_calls, list):
            return resolved
        for raw_call in raw_calls:
            if not isinstance(raw_call, dict):
                continue
            name = str(raw_call.get("name") or "")
            arguments = raw_call.get("arguments")
            if not name.startswith("workflow_") or not isinstance(arguments, dict):
                continue
            if workflow_id and "workflow_id" in arguments:
                arguments["workflow_id"] = workflow_id
            if name == "workflow_complete_node" and attempt_id:
                arguments["attempt_id"] = attempt_id
        return resolved

    @classmethod
    def _find_string_field(cls, value: Any, field: str) -> str:
        """Find the first non-empty string field in a decoded JSON value."""

        if isinstance(value, Mapping):
            candidate = value.get(field)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
            for item in value.values():
                found = cls._find_string_field(item, field)
                if found:
                    return found
        elif isinstance(value, (list, tuple)):
            for item in value:
                found = cls._find_string_field(item, field)
                if found:
                    return found
        return ""

    def _resolve_actor(self, context: ContextSnapshot) -> str:
        runtime_id = context.origin.runtime_id
        existing = self._runtime_bindings.get(runtime_id)
        if existing is not None:
            return existing

        if context.origin.parent_runtime_id is None:
            candidates = [
                actor_id
                for actor_id, actor in self._actors.items()
                if actor.get("selector", {}).get("role") == "main"
            ]
        else:
            initial_message = next(
                (
                    message.content
                    for message in context.messages
                    if message.role == "user"
                    and message.origin == "user"
                    and message.kind == "message"
                ),
                "",
            )
            candidates = [
                actor_id
                for actor_id, actor in self._actors.items()
                if actor_id not in self._actor_bindings
                and actor.get("selector", {}).get("role") == "child"
                and actor.get("selector", {}).get("agent_area")
                == context.origin.agent_area
                and actor.get("selector", {}).get("initial_message")
                == initial_message
            ]
        if not candidates:
            raise RuntimeError(
                "Mock replay could not bind runtime "
                f"'{runtime_id}' to an unclaimed actor."
            )
        # Two delegations may legitimately have the same area and task text.
        # Actor scripts are produced in creation order, so the first unclaimed
        # matching script is the deterministic binding in that case.
        actor_id = candidates[0]
        self._runtime_bindings[runtime_id] = actor_id
        self._actor_bindings[actor_id] = runtime_id
        return actor_id

    def consumed_count(self, actor_id: str = "main") -> int:
        """Return how many scripted responses one actor has consumed."""

        with self._lock:
            return int(self._indices.get(actor_id, 0))

    def remaining(self) -> dict[str, int]:
        """Return unconsumed response counts by actor."""

        with self._lock:
            return {
                actor_id: len(actor.get("responses", [])) - self._indices[actor_id]
                for actor_id, actor in self._actors.items()
            }

    def assert_consumed(self) -> None:
        """Fail when the replay ended before every model response was requested."""

        remaining = {key: value for key, value in self.remaining().items() if value}
        if remaining:
            raise AssertionError(f"Replay left unconsumed mock-agent responses: {remaining}")
