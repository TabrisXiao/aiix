"""Model gateway for OpenAI-first runtime integration."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from aiix.config.models import ModelCatalog
from aiix.domain.inference import CanonicalInferenceContext
from aiix.runtime.tool_registry import ToolDefinition
from aiix.security.secret_store import SecretStore, load_secret_from_environment
from aiix.runtime.usage_cost_plugin import OpenAIUsageCostPlugin, UsageCostPlugin, UsageSnapshot
from aiix.unit import AiixUnit, UnitStatus, UnitStatusCode

DEFAULT_OPENAI_SECRET_NAME = "openai_api_key"


@dataclass(slots=True)
class RequestedToolCall:
    """Represent one tool call requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ModelMessage:
    """Represent one model-facing conversation message."""

    role: str
    content: str
    tool_call_id: str | None = None
    name: str | None = None
    tool_calls: list[RequestedToolCall] = field(default_factory=list)


@dataclass(slots=True)
class ModelResponse:
    """Represent one parsed model response."""

    content: str
    tool_calls: list[RequestedToolCall] = field(default_factory=list)
    usage: UsageSnapshot | None = None


def canonical_gateway_inputs(
    context: CanonicalInferenceContext,
) -> tuple[list[ModelMessage], list[ToolDefinition], str]:
    """Convert canonical context into provider-neutral gateway inputs."""

    serialized_messages = [message.to_dict() for message in context.messages]
    messages = [
        ModelMessage(
            role=message.role,
            content=message.content,
            tool_call_id=(
                message.sys.parent_id if message.role == "tool" else None
            ),
            name=message.name,
            tool_calls=[
                RequestedToolCall(
                    id=tool_call.sys.info_id,
                    name=tool_call.name,
                    arguments=dict(serialized_tool_call["arguments"]),
                )
                for tool_call, serialized_tool_call in zip(
                    message.tool_calls,
                    serialized_message["tool_calls"],
                    strict=True,
                )
            ],
        )
        for message, serialized_message in zip(
            context.messages,
            serialized_messages,
            strict=True,
        )
    ]
    tools = [
        ToolDefinition(
            name=tool.name,
            description=tool.description,
            input_schema=dict(tool.to_dict()["input_schema"]),
        )
        for tool in context.tools
    ]
    return messages, tools, context.render_system_prompt()


class ModelGateway(Protocol):
    """Define the minimal interface for a model provider adapter."""

    def check_status(self) -> UnitStatus:
        """Return provider health."""

    def start(self) -> UnitStatus:
        """Initialize the provider."""

    def stop(self) -> UnitStatus:
        """Release the provider."""

    def reset(self) -> UnitStatus:
        """Restart the provider."""

    def complete_context(
        self,
        context: CanonicalInferenceContext,
    ) -> ModelResponse:
        """Convert and complete one canonical inference context."""

    def complete(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
        secret_name: str | None = None,
    ) -> ModelResponse:
        """Generate one model response from conversation messages and tools."""

    def complete_for_session(
        self,
        session_config: dict[str, Any],
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
    ) -> ModelResponse:
        """Generate one model response using provider/session config owned here."""


class ModelConfigurationError(RuntimeError):
    """Raised when the model gateway cannot be used safely."""


class RoutingModelGateway(AiixUnit):
    """Route configured model names to provider-protocol adapters."""

    def __init__(
        self,
        catalog: ModelCatalog,
        adapters: dict[str, ModelGateway],
        default_model: str,
    ) -> None:
        super().__init__()
        self._catalog = catalog
        self._adapters = {name.strip().lower(): adapter for name, adapter in adapters.items()}
        self._default_model = default_model
        self.start()

    def complete(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
        secret_name: str | None = None,
    ) -> ModelResponse:
        """Route a direct completion using the selected catalog entry."""

        selected_name = str(model or self._default_model).strip()
        try:
            backend = self._catalog.require(selected_name)
        except ValueError as exc:
            raise ModelConfigurationError(str(exc)) from exc
        adapter = self._adapters.get(backend.adapter_type)
        if adapter is None:
            raise ModelConfigurationError(
                f"Model '{selected_name}' uses unsupported adapter_type "
                f"'{backend.adapter_type}'."
            )
        return adapter.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=selected_name,
            secret_name=secret_name or backend.credential_name,
        )

    def complete_for_session(
        self,
        session_config: dict[str, Any],
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
    ) -> ModelResponse:
        """Resolve one agent's independently selected model adapter and credential."""

        selected_name = str(session_config.get("model", "") or self._default_model).strip()
        try:
            backend = self._catalog.require(selected_name)
        except ValueError as exc:
            raise ModelConfigurationError(str(exc)) from exc
        adapter_type = str(
            session_config.get("adapter_type") or backend.adapter_type
        ).strip().lower()
        credential_name = str(
            session_config.get("credential_name") or backend.credential_name
        ).strip()
        adapter = self._adapters.get(adapter_type)
        if adapter is None:
            raise ModelConfigurationError(
                f"Agent model '{selected_name}' uses unsupported adapter_type "
                f"'{adapter_type}'."
            )
        return adapter.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=selected_name,
            secret_name=credential_name,
        )

    def complete_context(
        self,
        context: CanonicalInferenceContext,
    ) -> ModelResponse:
        """Route one canonical context to its selected provider adapter."""

        adapter_type = context.target.adapter_type.strip().lower()
        adapter = self._adapters.get(adapter_type)
        if adapter is None:
            raise ModelConfigurationError(
                f"Agent model '{context.target.model}' uses unsupported "
                f"adapter_type '{adapter_type}'."
            )
        complete_context = getattr(adapter, "complete_context", None)
        if callable(complete_context):
            return complete_context(context)
        messages, tools, system_prompt = canonical_gateway_inputs(context)
        return adapter.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=context.target.model,
            secret_name=context.target.credential_name,
        )

    def check_status(self) -> UnitStatus:
        """Return router health, including provider-adapter failures."""

        own_status = super().check_status()
        if own_status.status is not UnitStatusCode.GOOD:
            return own_status
        for adapter_name, adapter in self._adapters.items():
            check = getattr(adapter, "check_status", None)
            if not callable(check):
                continue
            adapter_status = check()
            if adapter_status.status is not UnitStatusCode.GOOD:
                message = adapter_status.message or f"Adapter '{adapter_name}' is not started."
                return UnitStatus(adapter_status.status, message)
        return own_status

    def _on_start(self) -> None:
        """Start provider adapters that expose the unit lifecycle."""

        for adapter in self._adapters.values():
            start = getattr(adapter, "start", None)
            if callable(start):
                start()

    def _on_stop(self) -> None:
        """Stop provider adapters that expose the unit lifecycle."""

        for adapter in self._adapters.values():
            stop = getattr(adapter, "stop", None)
            if callable(stop):
                stop()


class OpenAIModelGateway(AiixUnit):
    """OpenAI-backed provider adapter for the prototype.

    The implementation keeps the API integration small on purpose. It uses the
    in-memory secret store so API keys do not leak into normal storage.
    """

    def __init__(
        self,
        secret_store: SecretStore,
        model: str = "gpt-4.1-mini",
        secret_name: str = DEFAULT_OPENAI_SECRET_NAME,
        usage_cost_plugin: UsageCostPlugin | None = None,
    ) -> None:
        """Store the configuration needed for OpenAI requests."""

        super().__init__()
        self._secret_store = secret_store
        self._model = model
        self._secret_name = secret_name
        self._usage_cost_plugin = usage_cost_plugin or OpenAIUsageCostPlugin()
        self.start()

    def has_api_key(self) -> bool:
        """Report whether the configured API key is available."""

        return self._secret_store.has_secret(self._secret_name)

    def get_masked_api_key(self) -> str | None:
        """Return a masked view of the configured API key."""

        return self._secret_store.get_masked_secret(self._secret_name)

    def complete(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
        secret_name: str | None = None,
    ) -> ModelResponse:
        """Call the OpenAI API and return one parsed response.

        The method supports iterative tool-calling flows by accepting prior
        assistant tool calls and tool result messages as part of the prompt.
        """

        resolved_secret_name = secret_name or self._secret_name
        load_secret_from_environment(self._secret_store, resolved_secret_name)
        api_key = self._secret_store.get_secret(resolved_secret_name)
        if not api_key:
            raise ModelConfigurationError(
                f"Missing required secret '{resolved_secret_name}' for OpenAI access."
            )

        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - depends on local environment
            raise ModelConfigurationError(
                "The 'openai' package is not installed in the current environment."
            ) from exc

        client = OpenAI(api_key=api_key)
        request_payload = self.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=model,
        )
        response = client.chat.completions.create(**request_payload)
        if not response.choices:
            return ModelResponse(content="")

        message = response.choices[0].message
        tool_calls: list[RequestedToolCall] = []
        if message.tool_calls:
            for tool_call in message.tool_calls:
                raw_arguments = tool_call.function.arguments or "{}"
                try:
                    parsed_arguments = json.loads(raw_arguments)
                    if not isinstance(parsed_arguments, dict):
                        parsed_arguments = {"value": parsed_arguments}
                except json.JSONDecodeError:
                    parsed_arguments = {"_raw_arguments": raw_arguments}
                tool_calls.append(
                    RequestedToolCall(
                        id=tool_call.id,
                        name=tool_call.function.name,
                        arguments=parsed_arguments,
                    )
                )

        resolved_model_name = str(getattr(response, "model", "") or request_payload["model"])
        usage_snapshot = self._usage_cost_plugin.build_usage_snapshot(
            model=resolved_model_name,
            usage=getattr(response, "usage", None),
        )
        return ModelResponse(
            content=message.content or "",
            tool_calls=tool_calls,
            usage=usage_snapshot,
        )

    def complete_context(
        self,
        context: CanonicalInferenceContext,
    ) -> ModelResponse:
        """Convert canonical context into the dedicated OpenAI request shape."""

        messages, tools, system_prompt = canonical_gateway_inputs(context)
        return self.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=context.target.model,
            secret_name=context.target.credential_name,
        )

    def complete_for_session(
        self,
        session_config: dict[str, Any],
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
    ) -> ModelResponse:
        """Resolve provider-specific session config here before completion."""

        return self.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=self._resolve_model_name(session_config),
            secret_name=self._resolve_credential_name(session_config),
        )

    def build_request_payload(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Build the exact OpenAI request payload used by this gateway.

        This helper exists so inspection/demo tools can show the LLM-facing JSON
        without needing to make a live API call.
        """

        payload_messages: list[dict[str, Any]] = []
        if system_prompt:
            payload_messages.append({"role": "system", "content": system_prompt})
        payload_messages.extend(self._to_openai_messages(messages))

        payload_tools = [self._tool_to_openai_payload(tool) for tool in tools]
        return {
            "model": model or self._model,
            "messages": payload_messages,
            "tools": payload_tools or None,
        }

    def _resolve_model_name(self, session_config: dict[str, Any]) -> str | None:
        """Resolve the model name from session config."""

        configured_model = session_config.get("model", "")
        return str(configured_model).strip() or None

    def _resolve_credential_name(self, session_config: dict[str, Any]) -> str | None:
        """Resolve the credential (secret) name to look up from session config."""

        configured_credential_name = session_config.get("credential_name", "")
        return str(configured_credential_name).strip() or None

    def _to_openai_messages(self, messages: list[ModelMessage]) -> list[dict[str, Any]]:
        """Convert model messages into OpenAI chat-completion messages."""

        payload_messages: list[dict[str, Any]] = []
        for message in messages:
            payload: dict[str, Any] = {"role": message.role, "content": message.content}
            if message.tool_call_id is not None:
                payload["tool_call_id"] = message.tool_call_id
            if message.name is not None:
                payload["name"] = message.name
            if message.tool_calls:
                payload["tool_calls"] = [
                    {
                        "id": tool_call.id,
                        "type": "function",
                        "function": {
                            "name": tool_call.name,
                            "arguments": json.dumps(tool_call.arguments),
                        },
                    }
                    for tool_call in message.tool_calls
                ]
            payload_messages.append(payload)
        return payload_messages

    def _tool_to_openai_payload(self, tool: ToolDefinition) -> dict[str, Any]:
        """Convert a tool definition into OpenAI function-tool format."""

        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.input_schema,
            },
        }
