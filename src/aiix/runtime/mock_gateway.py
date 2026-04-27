"""Mock model gateway for local smoke tests and UI integration checks."""

from __future__ import annotations

import json
import os

from aiix.runtime.model_gateway import ModelResponse, RequestedToolCall


class MockModelGateway:
    """Return deterministic responses without external model calls.

    The mock gateway exists so the stdio server and smoke-test path can be
    exercised end to end without a live API key or network access.
    """

    def complete(
        self,
        messages,
        tools,
        system_prompt=None,
        model=None,
        secret_name=None,
    ) -> ModelResponse:
        """Return a simple final response based on the latest user message."""

        _ = tools
        _ = system_prompt
        _ = model
        _ = secret_name

        forced_response = os.getenv("AIIX_MOCK_RESPONSE")
        if forced_response:
            return ModelResponse(content=forced_response)

        user_messages = [message for message in messages if message.role == "user"]
        latest_user_text = user_messages[-1].content if user_messages else ""
        tool_messages = [message for message in messages if message.role == "tool"]

        if latest_user_text in {"run mock stream tool", "what's my python version?"}:
            if not tool_messages:
                default_command = (
                    "python --version"
                    if latest_user_text == "what's my python version?"
                    else "echo mock stdout && echo mock stderr 1>&2 && echo mock done"
                )
                initial_message = (
                    "I will check your Python version now."
                    if latest_user_text == "what's my python version?"
                    else "I will run the mock shell tool now."
                )
                return ModelResponse(
                    content=initial_message,
                    tool_calls=[
                        RequestedToolCall(
                            id="tool_mock_stream",
                            name="shell_command",
                            arguments={
                                "command": os.getenv(
                                    "AIIX_MOCK_STREAM_COMMAND",
                                    default_command,
                                ),
                            },
                        )
                    ],
                )
            if latest_user_text == "what's my python version?":
                version_text = self._extract_tool_stdout(tool_messages[-1].content)
                if version_text:
                    return ModelResponse(content=f"Your Python version is {version_text}.")
                return ModelResponse(content="I could not determine your Python version.")
            return ModelResponse(content="Mock stream tool finished.")

        return ModelResponse(content=f"Mock reply: {latest_user_text}")

    def complete_for_session(
        self,
        session_config,
        messages,
        tools,
        system_prompt=None,
    ) -> ModelResponse:
        """Mirror the real gateway shape while ignoring provider specifics."""

        _ = session_config
        return self.complete(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
        )

    def _extract_tool_stdout(self, raw_tool_content: str) -> str:
        """Extract the first stdout line from one serialized tool result."""

        try:
            payload = json.loads(raw_tool_content)
        except json.JSONDecodeError:
            return ""

        if not isinstance(payload, dict):
            return ""
        output = payload.get("output")
        if not isinstance(output, dict):
            return ""
        stdout_text = output.get("stdout")
        if not isinstance(stdout_text, str):
            return ""
        return stdout_text.strip().splitlines()[0] if stdout_text.strip() else ""
