"""Exercise OpenAI Chat Completions and Responses adapter translation."""

from __future__ import annotations

import json

from aiix.config.models import ModelCatalog
from aiix.domain.context_graph import PromptPart
from aiix.domain.context_snapshot import ContextSnapshot, SnapshotNode
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolCall,
    CanonicalToolDefinition,
    InferenceOrigin,
    InferenceTarget,
    InformationMetadata,
)
from aiix.runtime.model_gateway import (
    ModelMessage,
    ModelConfigurationError,
    ModelResponse,
    OpenAIChatCompletionModelGateway,
    OpenAIResponseModelGateway,
    RequestedToolCall,
    RoutingModelGateway,
)
from aiix.runtime.tool_registry import ToolDefinition
from aiix.security.secret_store import InMemorySecretStore
from aiix.unit import AiixUnit


class _FakeResponsesResource:
    def __init__(self, responses: list[dict[str, object]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def create(self, **payload):
        self.calls.append(payload)
        return self._responses.pop(0)


class _FakeOpenAIClient:
    def __init__(self, responses: list[dict[str, object]]) -> None:
        self.responses = _FakeResponsesResource(responses)


class _RecordingResponseGateway(OpenAIResponseModelGateway):
    def __init__(self, client: _FakeOpenAIClient) -> None:
        self._recording_client = client
        super().__init__(InMemorySecretStore())

    def _create_client(self, secret_name: str) -> _FakeOpenAIClient:
        _ = secret_name
        return self._recording_client


class _RecordingAdapter(AiixUnit):
    def __init__(self, label: str) -> None:
        super().__init__()
        self.label = label
        self.models: list[str | None] = []
        self.start()

    def complete(
        self,
        messages,
        tools,
        system_prompt=None,
        model=None,
        secret_name=None,
    ) -> ModelResponse:
        _ = messages, tools, system_prompt, secret_name
        self.models.append(model)
        return ModelResponse(content=self.label)


def _tool_definition() -> ToolDefinition:
    return ToolDefinition(
        name="shell_command",
        description="Run a shell command.",
        input_schema={
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    )


def _canonical_context(
    messages: tuple[CanonicalMessage, ...],
) -> ContextSnapshot:
    tool = _tool_definition()
    return ContextSnapshot(
        origin=InferenceOrigin(
            session_id="sess_response_test",
            runtime_id="agent_main",
            agent_area="general",
            workspace="C:/workspace",
        ),
        target=InferenceTarget(
            model="gpt-5.6-luna",
            adapter_type="openai_response",
            credential_name="openai_api_key",
        ),
        prompt=(
            PromptPart(
                kind="internal_instruction",
                source="test",
                content="You are a test assistant.",
            ),
        ),
        path=(SnapshotNode(node_id="top_root", kind="topic", messages=messages),),
        tools=(
            CanonicalToolDefinition(
                name=tool.name,
                description=tool.description,
                input_schema=tool.input_schema,
            ),
        ),
    )


def main() -> int:
    """Run adapter payload, response, and continuation checks."""

    tool = _tool_definition()
    chat_gateway = OpenAIChatCompletionModelGateway(InMemorySecretStore())
    chat_payload = chat_gateway.build_request_payload(
        messages=[ModelMessage(role="user", content="Inspect Python.")],
        tools=[tool],
        model="gpt-4.1-mini",
    )
    assert chat_payload["messages"] == [
        {"role": "user", "content": "Inspect Python."}
    ]
    assert chat_payload["tools"][0]["function"]["name"] == "shell_command"
    assert "reasoning_effort" not in chat_payload

    luna_chat_payload = chat_gateway.build_request_payload(
        messages=[],
        tools=[tool],
        model="gpt-5.6-luna",
    )
    assert luna_chat_payload["reasoning_effort"] == "none"

    response_gateway = OpenAIResponseModelGateway(InMemorySecretStore())
    response_payload = response_gateway.build_request_payload(
        messages=[
            ModelMessage(role="user", content="Inspect Python."),
            ModelMessage(
                role="assistant",
                content="",
                tool_calls=[
                    RequestedToolCall(
                        id="call_local",
                        name="shell_command",
                        arguments={"command": "python --version"},
                    )
                ],
            ),
            ModelMessage(
                role="tool",
                content="Python 3.14.4",
                name="shell_command",
                tool_signature="call_local",
            ),
        ],
        tools=[tool],
        system_prompt="You are a test assistant.",
        model="gpt-5.6-luna",
    )
    assert response_payload["store"] is False
    assert response_payload["instructions"] == "You are a test assistant."
    assert response_payload["tools"][0] == {
        "type": "function",
        "name": "shell_command",
        "description": "Run a shell command.",
        "parameters": tool.input_schema,
        "strict": False,
    }
    assert response_payload["input"][1]["type"] == "function_call"
    assert response_payload["input"][2] == {
        "type": "function_call_output",
        "call_id": "call_local",
        "output": "Python 3.14.4",
    }
    assert "reasoning_effort" not in response_payload

    first_response = {
        "model": "gpt-5.6-luna",
        "output": [
            {
                "id": "rs_provider_1",
                "type": "reasoning",
                "summary": [],
                "encrypted_content": "encrypted-reasoning",
            },
            {
                "id": "fc_provider_1",
                "type": "function_call",
                "call_id": "call_provider_1",
                "name": "shell_command",
                "arguments": json.dumps({"command": "python --version"}),
                "status": "completed",
            },
        ],
        "usage": {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 20},
            "output_tokens": 30,
            "total_tokens": 130,
        },
    }
    second_response = {
        "model": "gpt-5.6-luna",
        "output": [
            {
                "id": "msg_provider_2",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Python 3.14.4 is installed.",
                        "annotations": [],
                    }
                ],
            }
        ],
        "usage": {
            "input_tokens": 180,
            "input_tokens_details": {"cached_tokens": 80},
            "output_tokens": 20,
            "total_tokens": 200,
        },
    }
    fake_client = _FakeOpenAIClient([first_response, second_response])
    recording_gateway = _RecordingResponseGateway(fake_client)

    user_message = CanonicalMessage(
        sys=InformationMetadata(info_id="info_user"),
        role="user",
        content="What is my Python version?",
    )
    first_result = recording_gateway.complete_context(
        _canonical_context((user_message,))
    )
    assert first_result.content == ""
    assert first_result.tool_calls == [
        RequestedToolCall(
            id="call_provider_1",
            name="shell_command",
            arguments={"command": "python --version"},
        )
    ]
    assert first_result.usage is not None
    assert first_result.usage.input_tokens == 100
    assert first_result.usage.cached_input_tokens == 20
    assert first_result.usage.output_tokens == 30

    # AgentRuntime assigns provider-neutral information IDs before persisting the
    # assistant/tool turn. The adapter must still correlate the local result to
    # the provider's original call_id when resuming the Responses request.
    assistant_tool_message = CanonicalMessage(
        sys=InformationMetadata(info_id="info_assistant", parent_id="info_user"),
        role="agent",
        origin="agent",
        content="",
        tool_calls=(
            CanonicalToolCall(
                sys=InformationMetadata(
                    info_id="info_local_call",
                    parent_id="info_assistant",
                ),
                name="shell_command",
                arguments={"command": "python --version"},
            ),
        ),
    )
    tool_message = CanonicalMessage(
        sys=InformationMetadata(
            info_id="info_tool_result",
            parent_id="info_local_call",
        ),
        role="user",
        origin="tool",
        kind="tool_result",
        name="shell_command",
        content="Python 3.14.4",
    )
    final_result = recording_gateway.complete_context(
        _canonical_context((user_message, assistant_tool_message, tool_message))
    )
    assert final_result.content == "Python 3.14.4 is installed."
    assert final_result.tool_calls == []

    first_call, second_call = fake_client.responses.calls
    assert first_call["input"] == [
        {"role": "user", "content": "What is my Python version?"}
    ]
    assert second_call["input"][1]["type"] == "reasoning"
    assert second_call["input"][1]["encrypted_content"] == "encrypted-reasoning"
    assert second_call["input"][2]["call_id"] == "call_provider_1"
    assert second_call["input"][3] == {
        "type": "function_call_output",
        "call_id": "call_provider_1",
        "output": "Python 3.14.4",
    }
    assert all(call["store"] is False for call in fake_client.responses.calls)

    chat_adapter = _RecordingAdapter("chat")
    responses_adapter = _RecordingAdapter("responses")
    router = RoutingModelGateway(
        catalog=ModelCatalog(
            {
                "gpt-4.1-mini": {
                    "adapter_type": "openai_chat_completion",
                    "credential_name": "openai_api_key",
                },
                "gpt-5.6-luna": {
                    "adapter_type": "openai_response",
                    "credential_name": "openai_api_key",
                },
                "gpt-5.6-sol": {
                    "adapter_type": "openai_response",
                    "credential_name": "openai_api_key",
                },
            }
        ),
        adapters={
            "openai_chat_completion": chat_adapter,
            "openai_response": responses_adapter,
        },
        default_model="gpt-4.1-mini",
    )
    assert router.complete([], [], model="gpt-4.1-mini").content == "chat"
    assert router.complete([], [], model="gpt-5.6-luna").content == "responses"
    assert router.complete([], [], model="gpt-5.6-sol").content == "responses"
    assert chat_adapter.models == ["gpt-4.1-mini"]
    assert responses_adapter.models == ["gpt-5.6-luna", "gpt-5.6-sol"]
    router.stop()

    old_adapter_router = RoutingModelGateway(
        catalog=ModelCatalog(
            {
                "old-model": {
                    "adapter_type": "openai",
                    "credential_name": "openai_api_key",
                }
            }
        ),
        adapters={
            "openai_chat_completion": _RecordingAdapter("chat"),
            "openai_response": _RecordingAdapter("responses"),
        },
        default_model="old-model",
    )
    try:
        old_adapter_router.complete([], [])
    except ModelConfigurationError as exc:
        assert "unsupported adapter_type 'openai'" in str(exc)
    else:
        raise AssertionError("The removed 'openai' adapter alias was accepted.")
    finally:
        old_adapter_router.stop()

    print("OpenAI Chat Completions + Responses adapters: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
