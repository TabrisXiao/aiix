"""Provider-neutral canonical inference records.

Messages, tool calls, and tool definitions are the leaf payloads of a context
snapshot (`aiix.domain.context_snapshot`); origin, target, and options describe the
inference it is for.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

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
    agent_area: str
    workspace: str
    parent_runtime_id: str | None = None


@dataclass(frozen=True, slots=True)
class InferenceTarget:
    """Hold resolved model routing properties without the credential value."""

    model: str
    adapter_type: str
    credential_name: str


@dataclass(frozen=True, slots=True)
class InferenceOptions:
    """Hold provider-neutral generation options."""

    max_output_tokens: int | None = 4096
    temperature: float | None = None
    stop_sequences: tuple[str, ...] = ()
