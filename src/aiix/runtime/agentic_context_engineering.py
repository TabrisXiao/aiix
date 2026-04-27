"""Agentic context engineering helpers for prompt and message preparation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aiix.config.prompt_collection import PromptCollection
from aiix.runtime.memory import SimpleMemoryService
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

    def __init__(
        self,
        prompt_collection: PromptCollection | None = None,
        memory_service: SimpleMemoryService | None = None,
    ) -> None:
        """Store the prompt collection used to resolve internal instructions."""

        self._prompt_collection = prompt_collection or PromptCollection()
        self._memory_service = memory_service

    def prepare_context(
        self,
        session_id: str,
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

        memory_sections: list[str] = []
        if self._memory_service is not None:
            if bool(session_config.get("enable_session_memory", True)):
                session_memory_block = self._memory_service.build_session_memory_block(session_id=session_id)
                if session_memory_block:
                    memory_sections.append(session_memory_block)

            # Scaffolds for later memory layers. These blocks stay disabled by
            # default until those memory types have a real implementation.
            if bool(session_config.get("enable_user_profile_memory", False)):
                user_profile_records = self._memory_service.list_user_profile_memory()
                if user_profile_records:
                    memory_sections.append(
                        "User profile memory:\n"
                        + "\n".join(f"- {record.content}" for record in user_profile_records)
                    )
            if bool(session_config.get("enable_long_term_memory", False)):
                long_term_records = self._memory_service.list_long_term_memory()
                if long_term_records:
                    memory_sections.append(
                        "Long-term memory:\n"
                        + "\n".join(f"- {record.content}" for record in long_term_records)
                    )

        assembled_system_prompt = self._prompt_collection.assemble_prompt_chain(
            instruction_names=normalized_instruction_names,
            user_system_prompt=user_system_prompt,
        )
        if memory_sections:
            assembled_system_prompt = (
                assembled_system_prompt + "\n\n" + "\n\n".join(memory_sections)
            ).strip()

        return PreparedModelContext(
            system_prompt=assembled_system_prompt,
            messages=list(messages),
        )
