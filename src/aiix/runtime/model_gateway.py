"""Model gateway for OpenAI-first runtime integration."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Protocol

from aiix.config.models import ModelCatalog
from aiix.domain.inference import CanonicalInferenceContext
from aiix.runtime.tool_registry import ToolDefinition
from aiix.security.secret_store import SecretStore, load_secret_from_environment
from aiix.runtime.usage_cost_plugin import OpenAIUsageCostPlugin, UsageCostPlugin, UsageSnapshot
from aiix.unit import AiixUnit, UnitStatus, UnitStatusCode

DEFAULT_OPENAI_SECRET_NAME = "openai_api_key"
OPENAI_CHAT_TOOL_REASONING_NONE_MODELS = frozenset({"gpt-5.6-luna"})


@dataclass(slots=True)
class RequestedToolCall:
    """Represent one tool call requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    # Provider call IDs are not execution identities, so AgentRuntime normally
    # mints a fresh signature. Scripted gateways may set this field to replay an
    # already-recorded tool/job identity and every later reference to it exactly.
    execution_signature: str | None = None


@dataclass(slots=True)
class ModelMessage:
    """Represent one model-facing conversation message."""

    role: str
    content: str
    origin: str = "user"
    kind: str = "message"
    tool_signature: str | None = None
    name: str | None = None
    tool_calls: list[RequestedToolCall] = field(default_factory=list)


@dataclass(slots=True)
class ModelResponse:
    """Represent one parsed model response."""

    content: str
    tool_calls: list[RequestedToolCall] = field(default_factory=list)
    usage: UsageSnapshot | None = None


SELF_EVIDENT_ORIGINS = frozenset({"user", "agent", "system"})


def project_message_content(content: str, *, origin: str, kind: str) -> str:
    """Prefix an origin tag onto content whose provenance the role cannot express.

    The canonical vocabulary keeps only `agent`/`user`/`system` roles, so a subagent
    report and a detached shell-job completion both project to `user`. Without an
    explicit tag the receiving agent cannot tell either one from the human it is
    talking to. Tool results are excluded because the provider's native call/result
    pairing already carries their provenance.
    """

    if kind != "message" or origin in SELF_EVIDENT_ORIGINS:
        return content
    return f"[origin: {origin}]\n{content}"


def build_provider_request_payload(
    context: CanonicalInferenceContext,
    secret_store: "SecretStore",
) -> dict[str, Any]:
    """Return the request body the provider adapter would send for one context.

    This is the *provider-facing* projection: the canonical context translated by
    the same `build_request_payload` the live path uses, so an inspection tool sees
    the actual API shape rather than a reconstruction of it. No client is created
    and no request is made, so it needs no credential.

    The adapter is chosen by `context.target.adapter_type`, exactly as
    `RoutingModelGateway` chooses it, which keeps this honest for a workspace whose
    composed gateway is a mock: what matters is the model the session selected, not
    what happens to be answering calls right now.
    """

    # Imported here rather than at module scope: `anthropic_gateway` imports this
    # module, so a top-level import would close the cycle.
    from aiix.runtime.anthropic_gateway import AnthropicModelGateway

    adapter_type = context.target.adapter_type.strip().lower()
    builders = {
        "openai_chat_completion": OpenAIChatCompletionModelGateway,
        "openai_response": OpenAIResponseModelGateway,
        "anthropic": AnthropicModelGateway,
    }
    builder = builders.get(adapter_type)
    if builder is None:
        raise ModelConfigurationError(
            f"Model '{context.target.model}' uses unsupported adapter_type "
            f"'{adapter_type}'."
        )
    adapter = builder(secret_store=secret_store)
    messages, tools, system_prompt = canonical_gateway_inputs(context)
    try:
        return adapter.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=context.target.model,
        )
    finally:
        adapter.stop()


def canonical_gateway_inputs(
    context: CanonicalInferenceContext,
) -> tuple[list[ModelMessage], list[ToolDefinition], str]:
    """Convert canonical context into provider-neutral gateway inputs."""

    serialized_messages = [message.to_dict() for message in context.messages]
    messages = [
        ModelMessage(
            role=(
                "tool"
                if message.kind == "tool_result"
                else "assistant"
                if message.role == "agent"
                else message.role
            ),
            content=project_message_content(
                message.content,
                origin=message.origin,
                kind=message.kind,
            ),
            origin=message.origin,
            kind=message.kind,
            tool_signature=(
                message.sys.parent_id if message.kind == "tool_result" else None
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


class _OpenAIModelGatewayBase(AiixUnit):
    """Share credentials and session routing across OpenAI API adapters.

    Provider-protocol translation remains in the concrete Chat Completions and
    Responses adapters below.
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

    def complete_context(
        self,
        context: CanonicalInferenceContext,
    ) -> ModelResponse:
        """Convert canonical context through this OpenAI adapter."""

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
        """Resolve provider-specific session config before completion."""

        return self.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=self._resolve_model_name(session_config),
            secret_name=self._resolve_credential_name(session_config),
        )

    def _create_client(self, secret_name: str) -> Any:
        """Create an authenticated OpenAI SDK client."""

        load_secret_from_environment(self._secret_store, secret_name)
        api_key = self._secret_store.get_secret(secret_name)
        if not api_key:
            raise ModelConfigurationError(
                f"Missing required secret '{secret_name}' for OpenAI access."
            )

        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - depends on local environment
            raise ModelConfigurationError(
                "The 'openai' package is not installed in the current environment."
            ) from exc
        return OpenAI(api_key=api_key)

    def _resolve_model_name(self, session_config: dict[str, Any]) -> str | None:
        """Resolve the model name from session config."""

        configured_model = session_config.get("model", "")
        return str(configured_model).strip() or None

    def _resolve_credential_name(self, session_config: dict[str, Any]) -> str | None:
        """Resolve the credential (secret) name from session config."""

        configured_credential_name = session_config.get("credential_name", "")
        return str(configured_credential_name).strip() or None


class OpenAIChatCompletionModelGateway(_OpenAIModelGatewayBase):
    """OpenAI Chat Completions adapter."""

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
        client = self._create_client(resolved_secret_name)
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

        resolved_model = model or self._model
        payload_tools = [self._tool_to_openai_payload(tool) for tool in tools]
        payload: dict[str, Any] = {
            "model": resolved_model,
            "messages": payload_messages,
            "tools": payload_tools or None,
        }
        if (
            payload_tools
            and resolved_model.strip().lower()
            in OPENAI_CHAT_TOOL_REASONING_NONE_MODELS
        ):
            # Chat Completions rejects Luna function tools with its default
            # reasoning effort. The Responses API supports both, but this
            # adapter intentionally remains on Chat Completions for now.
            payload["reasoning_effort"] = "none"
        return payload

    def _to_openai_messages(self, messages: list[ModelMessage]) -> list[dict[str, Any]]:
        """Convert model messages into OpenAI chat-completion messages."""

        payload_messages: list[dict[str, Any]] = []
        for message in messages:
            payload: dict[str, Any] = {"role": message.role, "content": message.content}
            if message.tool_signature is not None:
                payload["tool_call_id"] = message.tool_signature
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


@dataclass(slots=True)
class _OpenAIResponseContinuation:
    """Hold stateless Responses items while one AIIX tool loop is active."""

    model: str
    message_count: int
    input_items: list[dict[str, Any]]
    pending_calls: list[RequestedToolCall]


class OpenAIResponseModelGateway(_OpenAIModelGatewayBase):
    """OpenAI Responses API adapter with stateless tool-call continuation.

    AIIX owns durable conversation state. During one active model/tool loop this
    adapter temporarily preserves the Responses API's reasoning and function-call
    output Items, then replays them with local function results using ``store=False``.
    The continuation is discarded as soon as the model returns a final response.
    """

    def __init__(
        self,
        secret_store: SecretStore,
        model: str = "gpt-5.6-luna",
        secret_name: str = DEFAULT_OPENAI_SECRET_NAME,
        usage_cost_plugin: UsageCostPlugin | None = None,
    ) -> None:
        self._continuations: dict[tuple[str, str], _OpenAIResponseContinuation] = {}
        self._continuation_lock = threading.Lock()
        super().__init__(
            secret_store=secret_store,
            model=model,
            secret_name=secret_name,
            usage_cost_plugin=usage_cost_plugin,
        )

    def complete(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
        secret_name: str | None = None,
    ) -> ModelResponse:
        """Call the Responses API without an AIIX continuation identity."""

        request_payload = self.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=model,
        )
        response = self._create_client(
            secret_name or self._secret_name
        ).responses.create(**request_payload)
        return self._parse_response(response, str(request_payload["model"]))

    def complete_context(
        self,
        context: CanonicalInferenceContext,
    ) -> ModelResponse:
        """Complete canonical context and preserve active Responses tool state."""

        messages, tools, system_prompt = canonical_gateway_inputs(context)
        request_payload = self.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=context.target.model,
        )
        continuation_key = (
            context.origin.session_id,
            context.origin.runtime_id,
        )
        with self._continuation_lock:
            continuation = self._continuations.get(continuation_key)

        if continuation is not None and continuation.model == context.target.model:
            resumed_input = self._build_resumed_input(messages, continuation)
            if resumed_input is not None:
                request_payload["input"] = resumed_input
            else:
                self._clear_continuation(continuation_key)
        elif continuation is not None:
            self._clear_continuation(continuation_key)

        response = self._create_client(
            context.target.credential_name
        ).responses.create(**request_payload)
        model_response = self._parse_response(response, context.target.model)

        if model_response.tool_calls:
            response_items = self._serialize_response_items(response)
            input_items = request_payload.get("input", [])
            if not isinstance(input_items, list):
                input_items = []
            next_continuation = _OpenAIResponseContinuation(
                model=context.target.model,
                message_count=len(messages),
                input_items=[*input_items, *response_items],
                pending_calls=list(model_response.tool_calls),
            )
            with self._continuation_lock:
                self._continuations[continuation_key] = next_continuation
        else:
            self._clear_continuation(continuation_key)
        return model_response

    def build_request_payload(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Build the exact stateless Responses API payload."""

        payload: dict[str, Any] = {
            "model": model or self._model,
            "input": self._to_response_input(messages),
            "store": False,
        }
        if system_prompt:
            payload["instructions"] = system_prompt
        if tools:
            payload["tools"] = [self._tool_to_response_payload(tool) for tool in tools]
        return payload

    def _build_resumed_input(
        self,
        messages: list[ModelMessage],
        continuation: _OpenAIResponseContinuation,
    ) -> list[dict[str, Any]] | None:
        """Append local tool results to the exact preceding Responses output."""

        new_messages = messages[continuation.message_count :]
        if len(new_messages) != len(continuation.pending_calls) + 1:
            return None
        assistant_message = new_messages[0]
        if (
            assistant_message.role != "assistant"
            or len(assistant_message.tool_calls) != len(continuation.pending_calls)
        ):
            return None

        for local_call, provider_call in zip(
            assistant_message.tool_calls,
            continuation.pending_calls,
            strict=True,
        ):
            if (
                local_call.name != provider_call.name
                or local_call.arguments != provider_call.arguments
            ):
                return None

        function_outputs: list[dict[str, Any]] = []
        for message, provider_call in zip(
            new_messages[1:],
            continuation.pending_calls,
            strict=True,
        ):
            if message.role != "tool":
                return None
            if message.name is not None and message.name != provider_call.name:
                return None
            function_outputs.append(
                {
                    "type": "function_call_output",
                    "call_id": provider_call.id,
                    "output": message.content,
                }
            )
        return [*continuation.input_items, *function_outputs]

    def _parse_response(self, response: object, fallback_model: str) -> ModelResponse:
        """Normalize typed Responses output Items into AIIX's model response."""

        output_items = self._read_field(response, "output")
        if not isinstance(output_items, (list, tuple)):
            output_items = []

        tool_calls: list[RequestedToolCall] = []
        content_parts: list[str] = []
        for item in output_items:
            item_type = self._read_field(item, "type")
            if item_type == "function_call":
                raw_arguments = self._read_field(item, "arguments") or "{}"
                tool_calls.append(
                    RequestedToolCall(
                        id=str(
                            self._read_field(item, "call_id")
                            or self._read_field(item, "id")
                            or ""
                        ),
                        name=str(self._read_field(item, "name") or ""),
                        arguments=self._parse_arguments(raw_arguments),
                    )
                )
            elif item_type == "message":
                item_content = self._read_field(item, "content")
                if isinstance(item_content, (list, tuple)):
                    for part in item_content:
                        if self._read_field(part, "type") == "output_text":
                            text = self._read_field(part, "text")
                            if isinstance(text, str):
                                content_parts.append(text)

        output_text = self._read_field(response, "output_text")
        content = output_text if isinstance(output_text, str) else "".join(content_parts)
        resolved_model = str(self._read_field(response, "model") or fallback_model)
        usage_snapshot = self._usage_cost_plugin.build_usage_snapshot(
            model=resolved_model,
            usage=self._read_field(response, "usage"),
        )
        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            usage=usage_snapshot,
        )

    def _to_response_input(
        self,
        messages: list[ModelMessage],
    ) -> list[dict[str, Any]]:
        """Convert AIIX messages into typed Responses input Items."""

        input_items: list[dict[str, Any]] = []
        for message in messages:
            if message.role == "tool":
                if not message.tool_signature:
                    raise ModelConfigurationError(
                        "Responses tool-result messages require a tool signature."
                    )
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.tool_signature,
                        "output": message.content,
                    }
                )
                continue

            if message.content or not message.tool_calls:
                input_items.append(
                    {
                        "role": message.role,
                        "content": message.content,
                    }
                )
            for tool_call in message.tool_calls:
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": tool_call.id,
                        "name": tool_call.name,
                        "arguments": json.dumps(tool_call.arguments),
                    }
                )
        return input_items

    def _tool_to_response_payload(self, tool: ToolDefinition) -> dict[str, Any]:
        """Convert a tool definition into Responses' internally tagged shape."""

        return {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.input_schema,
            "strict": False,
        }

    def _serialize_response_items(self, response: object) -> list[dict[str, Any]]:
        """Serialize response output Items for stateless reasoning replay."""

        output_items = self._read_field(response, "output")
        if not isinstance(output_items, (list, tuple)):
            return []
        serialized: list[dict[str, Any]] = []
        for item in output_items:
            if isinstance(item, dict):
                serialized.append(dict(item))
                continue
            model_dump = getattr(item, "model_dump", None)
            if callable(model_dump):
                dumped = model_dump(mode="json", exclude_none=True)
                if isinstance(dumped, dict):
                    serialized.append(dumped)
        return serialized

    def _clear_continuation(self, key: tuple[str, str]) -> None:
        """Discard one completed or invalid provider continuation."""

        with self._continuation_lock:
            self._continuations.pop(key, None)

    @staticmethod
    def _read_field(payload: object, field_name: str) -> object:
        if isinstance(payload, dict):
            return payload.get(field_name)
        return getattr(payload, field_name, None)

    @staticmethod
    def _parse_arguments(raw_arguments: object) -> dict[str, Any]:
        if isinstance(raw_arguments, dict):
            return dict(raw_arguments)
        try:
            parsed = json.loads(str(raw_arguments))
        except json.JSONDecodeError:
            return {"_raw_arguments": str(raw_arguments)}
        return parsed if isinstance(parsed, dict) else {"value": parsed}

    def _on_stop(self) -> None:
        """Clear transient provider continuation state."""

        with self._continuation_lock:
            self._continuations.clear()
