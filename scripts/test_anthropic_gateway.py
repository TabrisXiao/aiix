"""Verify Anthropic request translation, response parsing, tools, and usage."""

from __future__ import annotations

import json
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from aiix.domain.context_snapshot import ContextSnapshot, SnapshotNode
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolCall,
    CanonicalToolDefinition,
    InferenceOrigin,
    InferenceTarget,
    InformationMetadata,
)
from aiix.runtime.anthropic_gateway import (
    AnthropicModelGateway,
    _replayable_content,
)
from aiix.runtime.model_gateway import (
    ModelMessage,
    RequestedToolCall,
    projected_gateway_inputs,
)
from aiix.runtime.tool_registry import ToolDefinition
from aiix.security.secret_store import InMemorySecretStore


class _FakeStream:
    """Mimic the SDK's stream manager: a context manager with a final message."""

    def __init__(self, response: object) -> None:
        self._response = response

    def __enter__(self) -> "_FakeStream":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def get_final_message(self) -> object:
        return self._response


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
        model="claude-sonnet-4-6",
    )

    assert payload["model"] == "claude-sonnet-4-6"
    assert payload["max_tokens"] == 64000
    assert "thinking" not in payload
    assert "fallbacks" not in payload
    assert "betas" not in payload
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

    context = ContextSnapshot(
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
        prompt=(),
        path=(
            SnapshotNode(
                node_id="top_root",
                kind="topic",
                messages=(
                    CanonicalMessage(
                        sys=InformationMetadata(info_id="info_user"),
                        role="user",
                        content="Use the nested tool schema.",
                    ),
                ),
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
    messages, tools, system_prompt = projected_gateway_inputs(context)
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
        def stream(self, **payload):
            captured["payload"] = payload
            return _FakeStream(response)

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
            model="claude-sonnet-4-6",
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


def _test_latest_model_request_options() -> None:
    """Always-thinking models opt into drop_block binding and refusal fallbacks."""

    gateway = AnthropicModelGateway(InMemorySecretStore())
    messages = [ModelMessage(role="user", content="Hello.")]

    default_payload = gateway.build_request_payload(messages, [])
    assert default_payload["model"] == "claude-opus-5-5"

    for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"):
        payload = gateway.build_request_payload(messages, [], model=model)
        assert payload["thinking"] == {
            "type": "adaptive",
            "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        }
        assert payload["fallbacks"] == "default"
        assert payload["betas"] == [
            "thinking-binding-controls-2026-08-01",
            "server-side-fallback-2026-07-01",
        ]

    haiku = gateway.build_request_payload(messages, [], model="claude-haiku-5-5")
    assert haiku["thinking"]["type"] == "adaptive"
    assert "fallbacks" not in haiku
    assert haiku["betas"] == ["thinking-binding-controls-2026-08-01"]
    print("latest-model request options: ok")


def _loop_context(messages: tuple[CanonicalMessage, ...]) -> ContextSnapshot:
    return ContextSnapshot(
        origin=InferenceOrigin(
            session_id="sess_thinking",
            runtime_id="agent_main",
            agent_area="software_engineering",
            workspace="C:\\workspace",
        ),
        target=InferenceTarget(
            model="claude-opus-5-5",
            adapter_type="anthropic",
            credential_name="claude_api_key",
        ),
        prompt=(),
        path=(SnapshotNode(node_id="top_root", kind="topic", messages=messages),),
        tools=(
            CanonicalToolDefinition(
                name="lookup",
                description="Look up one value.",
                input_schema={"type": "object", "properties": {}},
            ),
        ),
    )


def _test_thinking_replay_within_tool_loop() -> None:
    """Thinking blocks return unchanged with their tool results, then are dropped."""

    first_response = SimpleNamespace(
        model="claude-opus-5-5",
        stop_reason="tool_use",
        content=[
            {"type": "thinking", "thinking": "", "signature": "sig-1"},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"q": "x"}},
        ],
        usage=None,
    )
    final_response = SimpleNamespace(
        model="claude-opus-5-5",
        stop_reason="end_turn",
        content=[
            {"type": "thinking", "thinking": "", "signature": "sig-2"},
            {"type": "text", "text": "Done."},
        ],
        usage=None,
    )
    captured: list[dict[str, object]] = []
    responses = [first_response, final_response]

    class FakeBetaMessages:
        def stream(self, **payload):
            captured.append(payload)
            return _FakeStream(responses.pop(0))

    class FakeAnthropicClient:
        def __init__(self, api_key: str) -> None:
            self.beta = SimpleNamespace(messages=FakeBetaMessages())

    fake_module = ModuleType("anthropic")
    fake_module.Anthropic = FakeAnthropicClient
    store = InMemorySecretStore()
    store.set_secret("claude_api_key", "sk-ant-test")
    gateway = AnthropicModelGateway(store)

    user = CanonicalMessage(
        sys=InformationMetadata(info_id="info_user"),
        role="user",
        content="Look it up.",
    )
    with patch.dict(sys.modules, {"anthropic": fake_module}):
        first = gateway.complete_context(_loop_context((user,)))
        assert first.tool_calls[0].id == "toolu_1"
        assert captured[0]["extra_body"]["fallbacks"] == "default"
        assert "fallbacks" not in captured[0]

        # AIIX mints its own tool signature; the replay must map it back to the
        # provider's tool_use id.
        assistant = CanonicalMessage(
            sys=InformationMetadata(info_id="info_agent"),
            role="agent",
            content="",
            tool_calls=(
                CanonicalToolCall(
                    sys=InformationMetadata(info_id="aiix_sig_1"),
                    name="lookup",
                    arguments={"q": "x"},
                ),
            ),
        )
        tool_result = CanonicalMessage(
            sys=InformationMetadata(info_id="info_tool", parent_id="aiix_sig_1"),
            role="user",
            kind="tool_result",
            name="lookup",
            content='{"success": true, "output": "y"}',
        )
        second = gateway.complete_context(_loop_context((user, assistant, tool_result)))

    assert second.content == "Done."
    replayed = captured[1]["messages"]
    assert replayed[1]["content"][0] == {
        "type": "thinking",
        "thinking": "",
        "signature": "sig-1",
    }
    assert replayed[2]["content"][0]["tool_use_id"] == "toolu_1"
    assert gateway._continuations == {}
    print("thinking replay within tool loop: ok")


def _test_refusal_and_fallback_boundary() -> None:
    gateway = AnthropicModelGateway(InMemorySecretStore())
    refused = gateway._parse_response(
        SimpleNamespace(
            model="claude-opus-5-5",
            stop_reason="refusal",
            stop_details=SimpleNamespace(category="cyber"),
            content=[{"type": "tool_use", "id": "t", "name": "lookup", "input": {}}],
            usage=None,
        ),
        "claude-opus-5-5",
    )
    assert refused.tool_calls == []
    assert refused.content == "[The model declined this request (category: cyber).]"

    fell_back = SimpleNamespace(
        model="claude-opus-5",
        stop_reason="tool_use",
        content=[
            {"type": "thinking", "thinking": "", "signature": "declined"},
            {"type": "text", "text": "Partial. "},
            {"type": "tool_use", "id": "stale", "name": "lookup", "input": {}},
            {
                "type": "fallback",
                "from": {"model": "claude-opus-5-5"},
                "to": {"model": "claude-opus-5"},
            },
            {"type": "tool_use", "id": "live", "name": "lookup", "input": {}},
        ],
        usage=SimpleNamespace(
            input_tokens=10,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
            output_tokens=5,
        ),
    )
    parsed = gateway._parse_response(fell_back, "claude-opus-5-5")
    assert [call.id for call in parsed.tool_calls] == ["live"]
    assert parsed.usage is not None and parsed.usage.model == "claude-opus-5"
    assert [block["type"] for block in _replayable_content(fell_back)] == [
        "text",
        "tool_use",
    ]
    print("refusal + fallback boundary: ok")


def main() -> int:
    _test_request_translation()
    _test_background_completion_merges_after_tool_result()
    _test_canonical_schema_is_json_serializable()
    _test_response_translation_and_environment_key()
    _test_latest_model_request_options()
    _test_thinking_replay_within_tool_loop()
    _test_refusal_and_fallback_boundary()
    print("anthropic gateway test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
