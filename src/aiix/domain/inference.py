"""Provider-neutral canonical inference context records."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

CANONICAL_INFERENCE_CONTEXT_VERSION = 1


def _freeze_json(value: Any) -> Any:
    """Recursively freeze a JSON-compatible value for snapshot semantics."""

    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_json(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item) for item in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Canonical context contains a non-JSON value: {type(value).__name__}")


def _thaw_json(value: Any) -> Any:
    """Convert frozen JSON values into ordinary serializable containers."""

    if isinstance(value, Mapping):
        return {str(key): _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class InformationMetadata:
    """Identify one message or tool call and its primary semantic parent."""

    info_id: str
    parent_id: str | None = None

    def __post_init__(self) -> None:
        if not self.info_id.strip():
            raise ValueError("Canonical information info_id must not be empty.")
        if self.parent_id == self.info_id:
            raise ValueError("Canonical information cannot be its own parent.")

    def to_dict(self) -> dict[str, str | None]:
        return {"info_id": self.info_id, "parent_id": self.parent_id}


@dataclass(frozen=True, slots=True)
class CanonicalToolCall:
    """Describe one provider-neutral tool request as an information node."""

    sys: InformationMetadata
    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("Canonical tool-call name must not be empty.")
        object.__setattr__(self, "arguments", _freeze_json(self.arguments))

    def to_dict(self) -> dict[str, Any]:
        return {
            "sys": self.sys.to_dict(),
            "name": self.name,
            "arguments": _thaw_json(self.arguments),
        }

@dataclass(frozen=True, slots=True)
class CanonicalMessage:
    """Represent one provider-neutral message with general information lineage."""

    sys: InformationMetadata
    role: str
    content: str
    origin: str = "user"
    kind: str = "message"
    name: str | None = None
    tool_calls: tuple[CanonicalToolCall, ...] = ()

    def __post_init__(self) -> None:
        if self.role not in {"system", "user", "agent"}:
            raise ValueError(f"Unsupported canonical message role: {self.role}")
        if self.kind not in {"message", "tool_result"}:
            raise ValueError(f"Unsupported canonical message kind: {self.kind}")
        if self.kind == "tool_result" and self.role != "user":
            raise ValueError("Canonical tool results must use the user role.")
        if not self.origin.strip():
            raise ValueError("Canonical message origin must not be empty.")
        object.__setattr__(self, "tool_calls", tuple(self.tool_calls))

    def to_dict(self) -> dict[str, Any]:
        return {
            "sys": self.sys.to_dict(),
            "role": self.role,
            "content": self.content,
            "origin": self.origin,
            "kind": self.kind,
            "name": self.name,
            "tool_calls": [tool_call.to_dict() for tool_call in self.tool_calls],
        }


@dataclass(frozen=True, slots=True)
class CanonicalToolDefinition:
    """Describe one provider-neutral tool surface exposed for inference."""

    name: str
    description: str
    input_schema: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("Canonical tool-definition name must not be empty.")
        object.__setattr__(self, "input_schema", _freeze_json(self.input_schema))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": _thaw_json(self.input_schema),
        }


@dataclass(frozen=True, slots=True)
class InferenceOrigin:
    """Identify which session agent owns this context."""

    session_id: str
    runtime_id: str
    agent_type: str
    workspace: str
    parent_runtime_id: str | None = None


@dataclass(frozen=True, slots=True)
class InferenceTarget:
    """Hold resolved model routing properties without the credential value."""

    model: str
    adapter_type: str
    credential_name: str


@dataclass(frozen=True, slots=True)
class InstructionBlock:
    """Hold one ordered instruction or memory block with provenance."""

    kind: str
    source: str
    content: str


@dataclass(frozen=True, slots=True)
class InferenceOptions:
    """Hold provider-neutral generation options."""

    max_output_tokens: int | None = 4096
    temperature: float | None = None
    stop_sequences: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CanonicalInferenceContext:
    """Complete provider-neutral snapshot for one agent inference."""

    origin: InferenceOrigin
    target: InferenceTarget
    instructions: tuple[InstructionBlock, ...]
    messages: tuple[CanonicalMessage, ...]
    tools: tuple[CanonicalToolDefinition, ...]
    options: InferenceOptions = InferenceOptions()
    schema_version: int = CANONICAL_INFERENCE_CONTEXT_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != CANONICAL_INFERENCE_CONTEXT_VERSION:
            raise ValueError(
                f"Unsupported canonical context schema: {self.schema_version}"
            )
        if not self.origin.session_id or not self.origin.runtime_id:
            raise ValueError("Canonical context session_id and runtime_id are required.")
        if not self.target.model or not self.target.adapter_type:
            raise ValueError("Canonical context model and adapter_type are required.")
        object.__setattr__(self, "instructions", tuple(self.instructions))
        object.__setattr__(self, "messages", tuple(self.messages))
        object.__setattr__(self, "tools", tuple(self.tools))
        info_ids = [message.sys.info_id for message in self.messages]
        info_ids.extend(
            tool_call.sys.info_id
            for message in self.messages
            for tool_call in message.tool_calls
        )
        if len(info_ids) != len(set(info_ids)):
            raise ValueError("Canonical context information IDs must be unique.")
        tool_names = [tool.name for tool in self.tools]
        if len(tool_names) != len(set(tool_names)):
            raise ValueError("Canonical context tool names must be unique.")

    def render_system_prompt(self) -> str:
        """Render ordered instruction blocks for provider adapters."""

        return "\n\n".join(
            block.content.strip()
            for block in self.instructions
            if block.content.strip()
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the stable canonical JSON representation."""

        return {
            "schema_version": self.schema_version,
            "origin": {
                "session_id": self.origin.session_id,
                "runtime_id": self.origin.runtime_id,
                "agent_type": self.origin.agent_type,
                "workspace": self.origin.workspace,
                "parent_runtime_id": self.origin.parent_runtime_id,
            },
            "target": {
                "model": self.target.model,
                "adapter_type": self.target.adapter_type,
                "credential_name": self.target.credential_name,
            },
            "instructions": [
                {
                    "kind": block.kind,
                    "source": block.source,
                    "content": block.content,
                }
                for block in self.instructions
            ],
            "messages": [message.to_dict() for message in self.messages],
            "tools": [tool.to_dict() for tool in self.tools],
            "options": {
                "max_output_tokens": self.options.max_output_tokens,
                "temperature": self.options.temperature,
                "stop_sequences": list(self.options.stop_sequences),
            },
        }
