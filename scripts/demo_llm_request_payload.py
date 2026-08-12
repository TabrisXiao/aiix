"""Print the OpenAI request payloads that aiix would send to the LLM.

This script is for inspecting the LLM-facing JSON only. It does not print the
backend/ui transport frames, and it does not make a live API request.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.config.session_config import SessionConfigManager  # noqa: E402
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer  # noqa: E402
from aiix.runtime.memory import SimpleMemoryService  # noqa: E402
from aiix.runtime.model_gateway import (  # noqa: E402
    ModelMessage,
    OpenAIChatCompletionModelGateway,
    RequestedToolCall,
)
from aiix.runtime.runtime_environment import format_runtime_environment_heads_up  # noqa: E402
from aiix.runtime.shell_tool import build_default_tool_registry  # noqa: E402
from aiix.security.secret_store import InMemorySecretStore  # noqa: E402
from aiix.storage.filesystem import FilesystemStorageProvider  # noqa: E402


def print_payload(title: str, payload: dict[str, object]) -> None:
    """Print one inspection payload with a short header."""

    print(f"=== {title} ===")
    print(json.dumps(payload, indent=2, ensure_ascii=True))
    print()


def main() -> int:
    """Print the request payloads for a tool-calling Python-version example."""

    secret_store = InMemorySecretStore()
    config_manager = SessionConfigManager(secret_store)
    session_config = config_manager.resolve_config(None)
    storage = FilesystemStorageProvider(REPO_ROOT / "data-demo-llm-payload")
    memory_service = SimpleMemoryService(storage=storage)
    context_engineer = AgenticContextEngineer(memory_service=memory_service)
    tool_registry = build_default_tool_registry()
    gateway = OpenAIChatCompletionModelGateway(
        secret_store=secret_store,
        model=str(session_config.get("model", "gpt-4.1-mini")),
        secret_name=str(session_config.get("credential_name", "openai_api_key")),
    )

    initial_messages = [
        ModelMessage(role="system", content=format_runtime_environment_heads_up()),
        ModelMessage(role="user", content="what's my python version?"),
    ]
    initial_context = context_engineer.prepare_context(
        session_id="sess_demo",
        messages=initial_messages,
        session_config=session_config,
    )
    initial_payload = gateway.build_request_payload(
        messages=initial_context.messages,
        tools=tool_registry.list_definitions(),
        system_prompt=initial_context.system_prompt,
        model=str(session_config.get("model", "")) or None,
    )
    print_payload("Initial LLM Request", initial_payload)

    follow_up_messages = [
        ModelMessage(role="system", content=format_runtime_environment_heads_up()),
        ModelMessage(role="user", content="what's my python version?"),
        ModelMessage(
            role="assistant",
            content="I will check your Python version now.",
            tool_calls=[
                RequestedToolCall(
                    id="tool_mock_stream",
                    name="shell_command",
                    arguments={"command": "python --version"},
                )
            ],
        ),
        ModelMessage(
            role="tool",
            name="shell_command",
            tool_call_id="tool_mock_stream",
            content=json.dumps(
                {
                    "tool_name": "shell_command",
                    "success": True,
                    "return_code": 0,
                    "output": {
                        "command": "python --version",
                        "working_directory": None,
                        "stdout": "Python 3.14.4\n",
                        "stderr": "",
                    },
                    "error": None,
                },
                ensure_ascii=True,
            ),
        ),
    ]
    follow_up_context = context_engineer.prepare_context(
        session_id="sess_demo",
        messages=follow_up_messages,
        session_config=session_config,
    )
    follow_up_payload = gateway.build_request_payload(
        messages=follow_up_context.messages,
        tools=tool_registry.list_definitions(),
        system_prompt=follow_up_context.system_prompt,
        model=str(session_config.get("model", "")) or None,
    )
    print_payload("Follow-up LLM Request After Tool Result", follow_up_payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
