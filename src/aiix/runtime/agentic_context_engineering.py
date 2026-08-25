"""Build provider-neutral canonical inference contexts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiix.config.prompt_collection import PromptCollection
from aiix.domain.inference import (
    CanonicalInferenceContext,
    CanonicalMessage,
    CanonicalToolDefinition,
    InferenceOptions,
    InferenceOrigin,
    InferenceTarget,
    InstructionBlock,
)
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.tool_registry import ToolDefinition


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
        module_manager: "ModuleManager | None" = None,
    ) -> None:
        """Store the prompt collection used to resolve internal instructions."""

        self._prompt_collection = prompt_collection or PromptCollection()
        self._memory_service = memory_service
        self._module_manager = module_manager

    def prepare_context(
        self,
        origin: InferenceOrigin,
        target: InferenceTarget,
        messages: list[CanonicalMessage],
        tools: list[ToolDefinition],
        session_config: dict[str, Any],
        options: InferenceOptions | None = None,
        fallback_system_prompt: str | None = None,
    ) -> CanonicalInferenceContext:
        """Build the canonical context for one agent inference."""

        instruction_names = session_config.get("instruction_names", [])
        if not isinstance(instruction_names, list):
            instruction_names = []
        normalized_instruction_names = [
            item.strip() for item in instruction_names if isinstance(item, str) and item.strip()
        ]

        user_system_prompt = session_config.get("user_system_prompt")
        if not isinstance(user_system_prompt, str):
            user_system_prompt = ""

        instruction_blocks = [
            InstructionBlock(
                kind="internal_instruction",
                source=f"prompt:{instruction_name}",
                content=self._prompt_collection.load_prompt(instruction_name),
            )
            for instruction_name in normalized_instruction_names
        ]
        if user_system_prompt.strip():
            instruction_blocks.append(
                InstructionBlock(
                    kind="user_instruction",
                    source="agent_config:user_system_prompt",
                    content=user_system_prompt.strip(),
                )
            )

        if self._memory_service is not None:
            if bool(session_config.get("enable_session_memory", True)):
                session_memory_block = self._memory_service.build_session_memory_block(
                    session_id=origin.session_id
                )
                if session_memory_block:
                    instruction_blocks.append(
                        InstructionBlock(
                            kind="session_memory",
                            source=f"session:{origin.session_id}",
                            content=session_memory_block,
                        )
                    )

            # Scaffolds for later memory layers. These blocks stay disabled by
            # default until those memory types have a real implementation.
            if bool(session_config.get("enable_user_profile_memory", False)):
                user_profile_records = self._memory_service.list_user_profile_memory()
                if user_profile_records:
                    instruction_blocks.append(
                        InstructionBlock(
                            kind="user_memory",
                            source="user_profile",
                            content=(
                                "User profile memory:\n"
                                + "\n".join(
                                    f"- {record.content}"
                                    for record in user_profile_records
                                )
                            ),
                        )
                    )
            if bool(session_config.get("enable_long_term_memory", False)):
                long_term_records = self._memory_service.list_long_term_memory()
                if long_term_records:
                    instruction_blocks.append(
                        InstructionBlock(
                            kind="long_term_memory",
                            source="long_term_memory",
                            content=(
                                "Long-term memory:\n"
                                + "\n".join(
                                    f"- {record.content}"
                                    for record in long_term_records
                                )
                            ),
                        )
                    )

        if self._module_manager is not None:
            from aiix.modules.contracts import ModuleContextRequest

            instruction_blocks.extend(
                self._module_manager.contribute_context(
                    ModuleContextRequest(
                        origin=origin,
                        target=target,
                        messages=tuple(messages),
                        session_config=dict(session_config),
                    )
                )
            )

        if not instruction_blocks and fallback_system_prompt and fallback_system_prompt.strip():
            instruction_blocks.append(
                InstructionBlock(
                    kind="internal_instruction",
                    source="runtime:fallback_system_prompt",
                    content=fallback_system_prompt.strip(),
                )
            )

        canonical_tools = tuple(
            CanonicalToolDefinition(
                name=tool.name,
                description=tool.description,
                input_schema=tool.input_schema,
            )
            for tool in tools
        )
        return CanonicalInferenceContext(
            origin=origin,
            target=target,
            instructions=tuple(instruction_blocks),
            messages=tuple(messages),
            tools=canonical_tools,
            options=options or InferenceOptions(),
        )
