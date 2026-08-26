"""Verify Anthropic request translation, response parsing, tools, and usage."""

from __future__ import annotations

import json
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from aiix.domain.inference import (
    CanonicalInferenceContext,
    CanonicalMessage,
    CanonicalToolDefinition,
    InferenceOrigin,
    InferenceTarget,
    InformationMetadata,
)
from aiix.runtime.anthropic_gateway import AnthropicModelGateway
from aiix.runtime.model_gateway import (
    ModelMessage,
    RequestedToolCall,
    canonical_gateway_inputs,
)
from aiix.runtime.tool_registry import ToolDefinition
from aiix.security.secret_store import InMemorySecretStore


def _tool() -> ToolDefinition:
    return ToolDefinition(
        name="lookup",
        description="Look up one value.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )


def _conversation() -> list[ModelMessage]:
    return [
        ModelMessage(role="system", content="Runtime context."),
        ModelMessage(role="user", content="Find two values."),
        ModelMessage(
            role="assistant",
            content="I will look them up.",
            tool_calls=[
                RequestedToolCall(id="tool_1", name="lookup", arguments={"query": "one"}),
                RequestedToolCall(id="tool_2", name="lookup", arguments={"query": "two"}),
            ],
        ),
        ModelMessage(
            role="tool",
            tool_signature="tool_1",
            name="lookup",
            content='{"success": true, "output": "first"}',
        ),
        ModelMessage(
            role="tool",
            tool_signature="tool_2",
            name="lookup",
            content='{"success": false, "error": "not found"}',
        ),
    ]


def _test_request_translation() -> None:
    gateway = AnthropicModelGateway(InMemorySecretStore())
    payload = gateway.build_request_payload(
        messages=_conversation(),
        tools=[_tool()],
        system_prompt="Core policy.",
    )

    assert payload["model"] == "claude-sonnet-4-6"
    assert payload["max_tokens"] == 4096
    assert payload["system"] == "Core policy.\n\nRuntime context."
    assert [message["role"] for message in payload["messages"]] == [
        "user",
        "assistant",
        "user",
    ]

    assistant_blocks = payload["messages"][1]["content"]
    assert [block["type"] for block in assistant_blocks] == [
        "text",
        "tool_use",
        "tool_use",
    ]
    result_blocks = payload["messages"][2]["content"]
    assert [block["tool_use_id"] for block in result_blocks] == ["tool_1", "tool_2"]
    assert "is_error" not in result_blocks[0]
    assert result_blocks[1]["is_error"] is True
    assert payload["tools"][0]["input_schema"] == _tool().input_schema
    print("anthropic request translation: ok")


def _test_background_completion_merges_after_tool_result() -> None:
    """A background completion following a tool result must stay alternation-valid.

    Subagent and shell-job completions arrive as standalone role=user messages, so
    after a yielding tool turn they land directly behind that turn's tool_result --
    an adjacency the parent transcript never produced before. Anthropic requires
    strict alternation, so the two must merge into one user turn with the
    tool_result blocks still ahead of the text.
    """

    gateway = AnthropicModelGateway(InMemorySecretStore())
    payload = gateway.build_request_payload(
        messages=[
            ModelMessage(role="user", content="run subagent demo"),
            ModelMessage(
                role="assistant",
                content="Delegating.",
                tool_calls=[
                    RequestedToolCall(
                        id="tool_delegate_1",
                        name="start_subagent",
                        arguments={"task_name": "inspect"},
                    )
                ],
            ),
            ModelMessage(
                role="tool",
                tool_signature="tool_delegate_1",
                name="start_subagent",
                content='{"success": true, "output": {"runtime_id": "runtime_subagent_1"}}',
            ),
            ModelMessage(
                role="user",
                origin="subagent",
                content="[origin: subagent]\nSubagent completion:\n{}",
            ),
        ],
        tools=[_tool()],
    )

    assert [message["role"] for message in payload["messages"]] == [
        "user",
        "assistant",
        "user",
    ]
    merged_blocks = payload["messages"][2]["content"]
    assert [block["type"] for block in merged_blocks] == ["tool_result", "text"]
    assert merged_blocks[0]["tool_use_id"] == "tool_delegate_1"
    assert "[origin: subagent]" in merged_blocks[1]["text"]
    print("background completion merge after tool result: ok")


def _test_canonical_schema_is_json_serializable() -> None:
    """Thaw recursively frozen canonical schemas before provider encoding."""

    context = CanonicalInferenceContext(
        origin=InferenceOrigin(
            session_id="sess_serialization",
            runtime_id="agent_coding",
            agent_area="software_engineering",
            workspace="C:\\workspace",
        ),
        target=InferenceTarget(
            model="claude-sonnet-4-6",
            adapter_type="anthropic",
            credential_name="claude_api_key",
        ),
        instructions=(),
        messages=(
            CanonicalMessage(
                sys=InformationMetadata(info_id="info_user"),
                role="user",
                content="Use the nested tool schema.",
            ),
        ),
        tools=(
            CanonicalToolDefinition(
                name="nested",
                description="Exercise recursively frozen schema values.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "payload": {
                            "type": "object",
                            "properties": {"value": {"type": "string"}},
                        }
                    },
                },
            ),
        ),
    )
    messages, tools, system_prompt = canonical_gateway_inputs(context)
    gateway = AnthropicModelGateway(InMemorySecretStore())
    payload = gateway.build_request_payload(messages, tools, system_prompt)
    json.dumps(payload)
    assert isinstance(payload["tools"][0]["input_schema"]["properties"], dict)
    print("canonical schema JSON serialization: ok")


def _test_response_translation_and_environment_key() -> None:
    captured: dict[str, object] = {}
    response = SimpleNamespace(
        model="claude-sonnet-4-6",
        content=[
            SimpleNamespace(type="text", text="Checking."),
            SimpleNamespace(
                type="tool_use",
                id="tool_response",
                name="lookup",
                input={"query": "answer"},
            ),
        ],
        usage=SimpleNamespace(
            input_tokens=100,
            cache_creation_input_tokens=20,
            cache_read_input_tokens=10,
            output_tokens=30,
        ),
    )

    class FakeMessages:
        def create(self, **payload):
            captured["payload"] = payload
            return response

    class FakeAnthropicClient:
        def __init__(self, api_key: str) -> None:
            captured["api_key"] = api_key
            self.messages = FakeMessages()

    fake_module = ModuleType("anthropic")
    fake_module.Anthropic = FakeAnthropicClient
    store = InMemorySecretStore()
    gateway = AnthropicModelGateway(store)
    with patch.dict(sys.modules, {"anthropic": fake_module}), patch.dict(
        os.environ,
        {"ANTHROPIC_API_KEY": "sk-ant-from-environment"},
    ):
        result = gateway.complete(
            messages=[ModelMessage(role="user", content="Use the tool.")],
            tools=[_tool()],
        )

    assert captured["api_key"] == "sk-ant-from-environment"
    assert store.has_secret("claude_api_key")
    assert result.content == "Checking."
    assert result.tool_calls[0].id == "tool_response"
    assert result.tool_calls[0].arguments == {"query": "answer"}
    assert result.usage is not None
    assert result.usage.provider == "anthropic"
    assert result.usage.input_tokens == 130
    assert result.usage.cached_input_tokens == 10
    assert result.usage.output_tokens == 30
    assert result.usage.total_tokens == 160
    print("anthropic response + usage translation: ok")


def main() -> int:
    _test_request_translation()
    _test_background_completion_merges_after_tool_result()
    _test_canonical_schema_is_json_serializable()
    _test_response_translation_and_environment_key()
    print("anthropic gateway test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
