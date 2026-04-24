"""Agentic context engineering helpers for prompt and message preparation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aiix.config.prompt_collection import PromptCollection
from aiix.runtime.model_gateway import ModelMessage


@dataclass(slots=True)
class PreparedModelContext:
    """Hold the model-facing context built for one inference call."""

    system_prompt: str
    messages: list[ModelMessage]


class AgenticContextEngineer:
    """Assemble prompt instructions and model-facing messages for the runtime.

    The current implementation is intentionally small. It focuses on prompt
    instruction chaining so later memory injection and context-window policies
    can be added without pushing that logic into the model gateway.
    """

    def __init__(self, prompt_collection: PromptCollection | None = None) -> None:
        """Store the prompt collection used to resolve internal instructions."""

        self._prompt_collection = prompt_collection or PromptCollection()

    def prepare_context(
        self,
        messages: list[ModelMessage],
        session_config: dict[str, Any],
    ) -> PreparedModelContext:
        """Build the current model-facing context for one inference step."""

        instruction_names = session_config.get("instruction_names", [])
        if not isinstance(instruction_names, list):
            instruction_names = []
        normalized_instruction_names = [
            item.strip() for item in instruction_names if isinstance(item, str) and item.strip()
        ]

        user_system_prompt = session_config.get("user_system_prompt")
        if not isinstance(user_system_prompt, str):
            user_system_prompt = ""

        return PreparedModelContext(
            system_prompt=self._prompt_collection.assemble_prompt_chain(
                instruction_names=normalized_instruction_names,
                user_system_prompt=user_system_prompt,
            ),
            messages=list(messages),
        )
