"""Build provider-neutral canonical inference contexts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aiix.config.agent_areas import (
    MAIN_AGENT_AUDIENCE,
    SUBAGENT_AUDIENCE,
    AgentAreaRegistry,
)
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
        area_registry: AgentAreaRegistry | None = None,
        memory_service: SimpleMemoryService | None = None,
        module_manager: "ModuleManager | None" = None,
    ) -> None:
        """Store prompt assets and dynamic context contributors."""

        self._prompt_collection = prompt_collection or PromptCollection()
        self._area_registry = area_registry or AgentAreaRegistry(self._prompt_collection)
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

        audience = (
            SUBAGENT_AUDIENCE
            if origin.parent_runtime_id is not None
            else MAIN_AGENT_AUDIENCE
        )
        raw_area = session_config.get("agent_area")
        area_name = raw_area.strip() if isinstance(raw_area, str) else ""
        area = (
            self._area_registry.get_area(area_name, audience)
            if area_name
            else self._area_registry.get_default_area(audience)
        )
        audience_prompt = (
            "main_agent" if audience == MAIN_AGENT_AUDIENCE else "subagent"
        )

        user_system_prompt = session_config.get("user_system_prompt")
        if not isinstance(user_system_prompt, str):
            user_system_prompt = ""

        instruction_blocks: list[InstructionBlock] = [
            InstructionBlock(
                kind="working_area",
                source=f"prompt:{area.prompt_name}",
                content=self._prompt_collection.load_prompt(area.prompt_name),
            ),
            InstructionBlock(
                kind="behavior_guide",
                source=f"prompt:behaviors/{audience_prompt}",
                content=self._prompt_collection.load_prompt(
                    f"behaviors/{audience_prompt}"
                ),
            ),
        ]
        if user_system_prompt.strip():
            instruction_blocks.append(
                InstructionBlock(
                    kind="injection_note",
                    source="agent_config:user_system_prompt",
                    content=user_system_prompt.strip(),
                )
            )

        if fallback_system_prompt and fallback_system_prompt.strip():
            instruction_blocks.append(
                InstructionBlock(
                    kind="injection_note",
                    source="runtime:fallback_system_prompt",
                    content=fallback_system_prompt.strip(),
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
                            kind="injection_note",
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
                            kind="injection_note",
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
                            kind="injection_note",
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

            module_blocks = self._module_manager.contribute_context(
                ModuleContextRequest(
                    origin=origin,
                    target=target,
                    messages=tuple(messages),
                    session_config=dict(session_config),
                )
            )
            instruction_blocks.extend(
                InstructionBlock(
                    kind="injection_note",
                    source=block.source,
                    content=block.content,
                )
                for block in module_blocks
            )

        if tools:
            instruction_blocks.append(
                InstructionBlock(
                    kind="tool_instructions",
                    source=f"prompt:tools/{audience_prompt}",
                    content=self._prompt_collection.load_prompt(
                        f"tools/{audience_prompt}"
                    ),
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
