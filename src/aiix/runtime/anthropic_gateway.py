"""Anthropic Messages API adapter for the shared model gateway contract."""

from __future__ import annotations

import json
from typing import Any

from aiix.domain.inference import CanonicalInferenceContext
from aiix.runtime.model_gateway import (
    ModelConfigurationError,
    ModelMessage,
    ModelResponse,
    RequestedToolCall,
    canonical_gateway_inputs,
)
from aiix.runtime.tool_registry import ToolDefinition
from aiix.runtime.usage_cost_plugin import (
    AnthropicUsageCostPlugin,
    UsageCostPlugin,
)
from aiix.security.secret_store import SecretStore, load_secret_from_environment
from aiix.unit import AiixUnit

DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-6"
DEFAULT_ANTHROPIC_SECRET_NAME = "claude_api_key"


class AnthropicModelGateway(AiixUnit):
    """Call Claude through Anthropic's Messages API."""

    def __init__(
        self,
        secret_store: SecretStore,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        secret_name: str = DEFAULT_ANTHROPIC_SECRET_NAME,
        max_tokens: int = 4096,
        usage_cost_plugin: UsageCostPlugin | None = None,
    ) -> None:
        super().__init__()
        self._secret_store = secret_store
        self._model = model
        self._secret_name = secret_name
        self._max_tokens = max_tokens
        self._usage_cost_plugin = usage_cost_plugin or AnthropicUsageCostPlugin()
        self.start()

    def has_api_key(self) -> bool:
        """Return whether the configured Anthropic credential is available."""

        return self._secret_store.has_secret(self._secret_name)

    def get_masked_api_key(self) -> str | None:
        """Return a masked view of the configured Anthropic credential."""

        return self._secret_store.get_masked_secret(self._secret_name)

    def complete(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
        secret_name: str | None = None,
    ) -> ModelResponse:
        """Call the Anthropic Messages API and normalize its response."""

        resolved_secret_name = secret_name or self._secret_name
        load_secret_from_environment(self._secret_store, resolved_secret_name)
        api_key = self._secret_store.get_secret(resolved_secret_name)
        if not api_key:
            raise ModelConfigurationError(
                f"Missing required secret '{resolved_secret_name}' for Anthropic access."
            )

        try:
            from anthropic import Anthropic
        except ImportError as exc:  # pragma: no cover - depends on local environment
            raise ModelConfigurationError(
                "The 'anthropic' package is not installed in the current environment."
            ) from exc

        client = Anthropic(api_key=api_key)
        request_payload = self.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=model,
        )
        response = client.messages.create(**request_payload)

        text_blocks: list[str] = []
        tool_calls: list[RequestedToolCall] = []
        for block in getattr(response, "content", ()) or ():
            block_type = _read_field(block, "type")
            if block_type == "text":
                text_blocks.append(str(_read_field(block, "text") or ""))
            elif block_type == "tool_use":
                raw_input = _read_field(block, "input")
                arguments = dict(raw_input) if isinstance(raw_input, dict) else {"value": raw_input}
                tool_calls.append(
                    RequestedToolCall(
                        id=str(_read_field(block, "id") or ""),
                        name=str(_read_field(block, "name") or ""),
                        arguments=arguments,
                    )
                )

        resolved_model = str(
            getattr(response, "model", "") or request_payload["model"]
        )
        usage = self._usage_cost_plugin.build_usage_snapshot(
            model=resolved_model,
            usage=getattr(response, "usage", None),
        )
        return ModelResponse(
            content="".join(text_blocks),
            tool_calls=tool_calls,
            usage=usage,
        )

    def complete_context(
        self,
        context: CanonicalInferenceContext,
    ) -> ModelResponse:
        """Convert canonical context into the dedicated Anthropic request shape."""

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
        """Resolve the model and credential from a session config."""

        return self.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=str(session_config.get("model", "")).strip() or None,
            secret_name=str(session_config.get("credential_name", "")).strip() or None,
        )

    def build_request_payload(
        self,
        messages: list[ModelMessage],
        tools: list[ToolDefinition],
        system_prompt: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Translate the shared conversation into Anthropic Messages API input."""

        system_sections = [system_prompt.strip()] if system_prompt and system_prompt.strip() else []
        for message in messages:
            if message.role == "system" and message.content.strip():
                system_sections.append(message.content.strip())

        payload: dict[str, Any] = {
            "model": model or self._model,
            "max_tokens": self._max_tokens,
            "messages": self._to_anthropic_messages(messages),
        }
        if system_sections:
            payload["system"] = "\n\n".join(system_sections)
        if tools:
            payload["tools"] = [self._tool_to_anthropic_payload(tool) for tool in tools]
        return payload

    def _to_anthropic_messages(
        self,
        messages: list[ModelMessage],
    ) -> list[dict[str, Any]]:
        """Convert roles, tool uses, and tool results to Anthropic content blocks."""

        payload_messages: list[dict[str, Any]] = []
        collecting_tool_results = False
        for message in messages:
            if message.role == "system":
                continue

            if message.role == "tool":
                result_block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": message.tool_signature or "",
                    "content": message.content,
                }
                if _tool_result_is_error(message.content):
                    result_block["is_error"] = True
                if collecting_tool_results:
                    payload_messages[-1]["content"].append(result_block)
                else:
                    payload_messages.append(
                        {"role": "user", "content": [result_block]}
                    )
                    collecting_tool_results = True
                continue

            collecting_tool_results = False
            if message.role == "assistant":
                content_blocks: list[dict[str, Any]] = []
                if message.content:
                    content_blocks.append({"type": "text", "text": message.content})
                content_blocks.extend(
                    {
                        "type": "tool_use",
                        "id": tool_call.id,
                        "name": tool_call.name,
                        "input": tool_call.arguments,
                    }
                    for tool_call in message.tool_calls
                )
                payload_messages.append(
                    {
                        "role": "assistant",
                        "content": content_blocks if content_blocks else "",
                    }
                )
                continue

            if message.role != "user":
                raise ModelConfigurationError(
                    f"Anthropic adapter does not support message role '{message.role}'."
                )
            payload_messages.append({"role": "user", "content": message.content})

        return _merge_adjacent_roles(payload_messages)

    @staticmethod
    def _tool_to_anthropic_payload(tool: ToolDefinition) -> dict[str, Any]:
        """Convert one shared tool definition to Anthropic's schema."""

        return {
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema,
        }


def _read_field(payload: object, field_name: str) -> object:
    """Read one field from an SDK object or dictionary."""

    if isinstance(payload, dict):
        return payload.get(field_name)
    return getattr(payload, field_name, None)


def _tool_result_is_error(content: str) -> bool:
    """Infer Anthropic's optional is_error flag from the shared tool result."""

    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(parsed, dict) and parsed.get("success") is False


def _merge_adjacent_roles(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge neighboring equal roles for providers requiring alternation."""

    merged: list[dict[str, Any]] = []
    for message in messages:
        if not merged or merged[-1].get("role") != message.get("role"):
            merged.append(dict(message))
            continue
        previous = merged[-1]
        left = previous.get("content")
        right = message.get("content")
        if isinstance(left, list) or isinstance(right, list):
            left_blocks = left if isinstance(left, list) else ([{"type": "text", "text": str(left)}] if left else [])
            right_blocks = right if isinstance(right, list) else ([{"type": "text", "text": str(right)}] if right else [])
            previous["content"] = [*left_blocks, *right_blocks]
        else:
            previous["content"] = "\n\n".join(
                part for part in (str(left or ""), str(right or "")) if part
            )
    return merged
