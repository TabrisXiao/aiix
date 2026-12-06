"""Anthropic Messages API adapter for the shared model gateway contract."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, replace
from typing import Any

from aiix.domain.context_snapshot import ContextSnapshot
from aiix.runtime.model_gateway import (
    ModelConfigurationError,
    ModelMessage,
    ModelResponse,
    RequestedToolCall,
    projected_gateway_inputs,
)
from aiix.runtime.tool_registry import ToolDefinition
from aiix.runtime.usage_cost_plugin import (
    AnthropicUsageCostPlugin,
    UsageCostPlugin,
)
from aiix.security.secret_store import SecretStore, load_secret_from_environment
from aiix.unit import AiixUnit

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"
DEFAULT_ANTHROPIC_SECRET_NAME = "claude_api_key"
# Thinking counts toward max_tokens on the always-thinking models, so the cap
# leaves room for reasoning plus the visible reply. Requests stream so a cap this
# large stays clear of the SDK's non-streaming HTTP timeout guard.
DEFAULT_ANTHROPIC_MAX_TOKENS = 64000

# Models whose thinking blocks are bound to the conversation prefix ("preserved
# thinking"). Requests opt into dropping a mismatched block instead of failing.
PRESERVED_THINKING_MODELS = frozenset(
    {
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    }
)
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
# Models whose classifier refusals can be retried server-side on the model
# Anthropic recommends for the refusal category. Haiku 5.5 has no fallback.
SERVER_FALLBACK_MODELS = frozenset(
    {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5"}
)
SERVER_FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Request fields newer than the oldest supported SDK's typed parameters.
_EXTRA_BODY_FIELDS = ("thinking", "fallbacks")


@dataclass(slots=True)
class _AnthropicToolLoopContinuation:
    """Hold the exact provider turns of one active AIIX tool loop.

    Thinking blocks must return unchanged with the assistant turn that carried
    them while its tool results are pending. AIIX's durable transcript stores only
    text and tool calls, so the adapter keeps the raw provider history for the
    loop and discards it once the model returns a final response.
    """

    model: str
    message_count: int
    payload_messages: list[dict[str, Any]]
    assistant_content: list[dict[str, Any]]
    pending_calls: list[RequestedToolCall]


class AnthropicModelGateway(AiixUnit):
    """Call Claude through Anthropic's Messages API."""

    def __init__(
        self,
        secret_store: SecretStore,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        secret_name: str = DEFAULT_ANTHROPIC_SECRET_NAME,
        max_tokens: int = DEFAULT_ANTHROPIC_MAX_TOKENS,
        usage_cost_plugin: UsageCostPlugin | None = None,
    ) -> None:
        super().__init__()
        self._continuations: dict[tuple[str, str], _AnthropicToolLoopContinuation] = {}
        self._continuation_lock = threading.Lock()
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

        request_payload = self.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=model,
        )
        response = self._send(request_payload, secret_name or self._secret_name)
        return self._parse_response(response, str(request_payload["model"]))

    def complete_context(
        self,
        context: ContextSnapshot,
    ) -> ModelResponse:
        """Complete canonical context and replay active tool-loop thinking."""

        messages, tools, system_prompt = projected_gateway_inputs(context)
        request_payload = self.build_request_payload(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            model=context.target.model,
        )
        continuation_key = (context.origin.session_id, context.origin.runtime_id)
        with self._continuation_lock:
            continuation = self._continuations.get(continuation_key)

        if continuation is not None and continuation.model == request_payload["model"]:
            resumed_messages = self._build_resumed_messages(messages, continuation)
            if resumed_messages is not None:
                request_payload["messages"] = resumed_messages
            else:
                self._clear_continuation(continuation_key)
        elif continuation is not None:
            self._clear_continuation(continuation_key)

        response = self._send(request_payload, context.target.credential_name)
        model_response = self._parse_response(response, str(request_payload["model"]))

        if model_response.tool_calls:
            next_continuation = _AnthropicToolLoopContinuation(
                model=str(request_payload["model"]),
                message_count=len(messages),
                payload_messages=list(request_payload["messages"]),
                assistant_content=_replayable_content(response),
                pending_calls=list(model_response.tool_calls),
            )
            with self._continuation_lock:
                self._continuations[continuation_key] = next_continuation
        else:
            self._clear_continuation(continuation_key)
        return model_response

    def _send(self, request_payload: dict[str, Any], secret_name: str) -> object:
        """Stream one Messages request and return the accumulated final message."""

        load_secret_from_environment(self._secret_store, secret_name)
        api_key = self._secret_store.get_secret(secret_name)
        if not api_key:
            raise ModelConfigurationError(
                f"Missing required secret '{secret_name}' for Anthropic access."
            )

        try:
            from anthropic import Anthropic
        except ImportError as exc:  # pragma: no cover - depends on local environment
            raise ModelConfigurationError(
                "The 'anthropic' package is not installed in the current environment."
            ) from exc

        client = Anthropic(api_key=api_key)
        arguments = dict(request_payload)
        betas = arguments.pop("betas", None)
        extra_body = {
            field: arguments.pop(field)
            for field in _EXTRA_BODY_FIELDS
            if field in arguments
        }
        if extra_body:
            arguments["extra_body"] = extra_body
        if betas:
            stream = client.beta.messages.stream(betas=betas, **arguments)
        else:
            stream = client.messages.stream(**arguments)
        with stream as active_stream:
            return active_stream.get_final_message()

    def _parse_response(self, response: object, fallback_model: str) -> ModelResponse:
        """Normalize content blocks, refusals, and usage into a model response."""

        blocks = list(getattr(response, "content", ()) or ())
        boundary = _last_fallback_index(blocks)
        text_blocks: list[str] = []
        tool_calls: list[RequestedToolCall] = []
        for index, block in enumerate(blocks):
            block_type = _read_field(block, "type")
            if block_type == "text":
                text_blocks.append(str(_read_field(block, "text") or ""))
            elif block_type == "tool_use" and index > boundary:
                # Tool calls from a model declined mid-output never ran and are
                # not part of the fallback model's continuation.
                raw_input = _read_field(block, "input")
                arguments = dict(raw_input) if isinstance(raw_input, dict) else {"value": raw_input}
                tool_calls.append(
                    RequestedToolCall(
                        id=str(_read_field(block, "id") or ""),
                        name=str(_read_field(block, "name") or ""),
                        arguments=arguments,
                    )
                )

        content = "".join(text_blocks)
        if _read_field(response, "stop_reason") == "refusal":
            tool_calls = []
            stop_details = _read_field(response, "stop_details")
            category = _read_field(stop_details, "category") if stop_details else None
            notice = (
                f"[The model declined this request (category: {category}).]"
                if category
                else "[The model declined this request.]"
            )
            content = f"{content}\n\n{notice}" if content else notice

        resolved_model = str(getattr(response, "model", "") or fallback_model)
        usage = self._usage_cost_plugin.build_usage_snapshot(
            model=resolved_model,
            usage=getattr(response, "usage", None),
        )
        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            usage=usage,
        )

    def _build_resumed_messages(
        self,
        messages: list[ModelMessage],
        continuation: _AnthropicToolLoopContinuation,
    ) -> list[dict[str, Any]] | None:
        """Append new turns to the exact provider history of the active loop."""

        new_messages = messages[continuation.message_count :]
        if not new_messages:
            return None
        assistant_message = new_messages[0]
        if (
            assistant_message.role != "assistant"
            or len(assistant_message.tool_calls) != len(continuation.pending_calls)
        ):
            return None

        provider_ids: dict[str, str] = {}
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
            provider_ids[local_call.id] = provider_call.id

        tail = [
            replace(
                message,
                tool_signature=provider_ids.get(
                    message.tool_signature or "", message.tool_signature
                ),
            )
            for message in new_messages[1:]
        ]
        return _merge_adjacent_roles(
            [
                *continuation.payload_messages,
                {"role": "assistant", "content": list(continuation.assistant_content)},
                *self._to_anthropic_messages(tail),
            ]
        )

    def _clear_continuation(self, key: tuple[str, str]) -> None:
        """Discard one completed or invalid tool-loop continuation."""

        with self._continuation_lock:
            self._continuations.pop(key, None)

    def _on_stop(self) -> None:
        """Clear transient provider continuation state."""

        with self._continuation_lock:
            self._continuations.clear()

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

        resolved_model = model or self._model
        payload: dict[str, Any] = {
            "model": resolved_model,
            "max_tokens": self._max_tokens,
            "messages": self._to_anthropic_messages(messages),
        }
        if system_sections:
            payload["system"] = "\n\n".join(system_sections)
        if tools:
            payload["tools"] = [self._tool_to_anthropic_payload(tool) for tool in tools]

        normalized_model = resolved_model.strip().lower()
        betas: list[str] = []
        if normalized_model in PRESERVED_THINKING_MODELS:
            # AIIX keeps its history append-only, but a system prompt or tool list
            # that changes mid-loop should cost the stale reasoning, not the turn.
            payload["thinking"] = {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            }
            betas.append(THINKING_BINDING_BETA)
        if normalized_model in SERVER_FALLBACK_MODELS:
            payload["fallbacks"] = "default"
            betas.append(SERVER_FALLBACK_BETA)
        if betas:
            payload["betas"] = betas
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


def _last_fallback_index(blocks: list[object]) -> int:
    """Return the index of the final server-side fallback marker, or -1."""

    for index in range(len(blocks) - 1, -1, -1):
        if _read_field(blocks[index], "type") == "fallback":
            return index
    return -1


def _replayable_content(response: object) -> list[dict[str, Any]]:
    """Serialize an assistant response for replay inside the same tool loop.

    Thinking blocks return byte-for-byte. After a mid-output fallback only text
    survives from before the final ``fallback`` marker, and the marker itself is
    an audit record that is not echoed.
    """

    blocks = list(getattr(response, "content", ()) or ())
    boundary = _last_fallback_index(blocks)
    replay: list[dict[str, Any]] = []
    for index, block in enumerate(blocks):
        serialized = _serialize_block(block)
        if serialized is None:
            continue
        block_type = serialized.get("type")
        if block_type == "fallback" or (index < boundary and block_type != "text"):
            continue
        replay.append(serialized)
    return replay


def _serialize_block(block: object) -> dict[str, Any] | None:
    """Convert one SDK content block into request JSON."""

    if isinstance(block, dict):
        return dict(block)
    model_dump = getattr(block, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="json", exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    fields = getattr(block, "__dict__", None)
    if isinstance(fields, dict):
        return {key: value for key, value in fields.items() if value is not None}
    return None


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
