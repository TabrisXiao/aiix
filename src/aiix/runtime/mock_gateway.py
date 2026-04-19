"""Mock model gateway for local smoke tests and UI integration checks."""

from __future__ import annotations

import os

from aiix.runtime.model_gateway import ModelResponse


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
        return ModelResponse(content=f"Mock reply: {latest_user_text}")
