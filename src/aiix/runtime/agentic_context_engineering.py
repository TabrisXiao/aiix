"""Build the per-inference context snapshot for one agent."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiix.config.agent_areas import (
    MAIN_AGENT_AUDIENCE,
    SUBAGENT_AUDIENCE,
    AgentAreaRegistry,
)
from aiix.config.prompt_collection import PromptCollection
from aiix.domain.context_graph import ROOT_TOPIC_ID, PromptPart
from aiix.domain.context_snapshot import ContextSnapshot, SnapshotNode
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolDefinition,
    InferenceOptions,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.runtime.memory import SimpleMemoryService
from aiix.runtime.tool_registry import ToolDefinition

# A prompt file large enough to crowd out the conversation is a mistake, not a
# preference. The bound matches the one internet artifact reads already use.
_INSTRUCTION_PROMPT_MAX_BYTES = 65536

if TYPE_CHECKING:
    from aiix.modules.manager import ModuleManager
    from aiix.runtime.topic_context import TopicContextFrame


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

    @staticmethod
    def _load_instruction_prompt(
        raw_path: Any,
        *,
        workspace: str,
    ) -> tuple[str, str] | None:
        """Read the user's instruction-prompt file, or return `None`.

        The config stores a path rather than prose so the instruction can be edited
        in a real file instead of a JSON string. A relative path resolves against the
        agent's workspace; an absolute one is used as given.

        A missing or unreadable file yields no block rather than an error: an
        instruction the user added must never be able to fail a turn. The omission is
        still visible — every block carries provenance, so `/debug.context.dump`
        shows the absence directly.
        """

        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        candidate = Path(raw_path.strip()).expanduser()
        if not candidate.is_absolute() and workspace:
            candidate = Path(workspace) / candidate
        try:
            if candidate.stat().st_size > _INSTRUCTION_PROMPT_MAX_BYTES:
                return None
            content = candidate.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not content:
            return None
        return str(candidate), content

    def prepare_context(
        self,
        origin: InferenceOrigin,
        target: InferenceTarget,
        messages: list[CanonicalMessage],
        tools: list[ToolDefinition],
        session_config: dict[str, Any],
        options: InferenceOptions | None = None,
        fallback_system_prompt: str | None = None,
        frame: "TopicContextFrame | None" = None,
    ) -> ContextSnapshot:
        """Build the context snapshot for one agent inference.

        The prompt node's parts are assembled here: `instructions` (area, behavior,
        memory rules, the user's instruction file, fallback, tool instructions) and
        `custom` content (behavior and conversation memory, module context). The
        conversation becomes the single path node: the session's root topic, or
        under the topic context engine the ACTIVE topic `frame` names, whose
        index/results/guidance become the snapshot's graph section. The *messages*
        a frame selects are resolved by the engine, so this stays the single
        prompt-producing boundary either way.
        """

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


        prompt_parts: list[PromptPart] = [
            PromptPart(
                kind="working_area",
                source=f"prompt:{area.prompt_name}",
                content=self._prompt_collection.load_prompt(area.prompt_name),
            ),
            PromptPart(
                kind="behavior_guide",
                source=f"prompt:behaviors/{audience_prompt}",
                content=self._prompt_collection.load_prompt(
                    f"behaviors/{audience_prompt}"
                ),
            ),
        ]
        # Remembered behavior preferences belong with the behavior guide rather
        # than among memory notes: they direct how the agent works.
        memory_enabled = self._memory_service is not None and bool(
            session_config.get("enable_memory", True)
        )
        if memory_enabled:
            prompt_parts.append(
                PromptPart(
                    kind="behavior_guide",
                    source="prompt:behaviors/memory",
                    content=self._prompt_collection.load_prompt("behaviors/memory"),
                )
            )
            behavior_block = self._memory_service.behavior_block(origin.session_id)
            if behavior_block:
                prompt_parts.append(
                    PromptPart(
                        kind="behavior_guide",
                        source="memory:behavior",
                        content=behavior_block,
                        section="custom",
                    )
                )
        instruction_file = self._load_instruction_prompt(
            session_config.get("instruction_prompt"),
            workspace=origin.workspace,
        )
        if instruction_file is not None:
            source_path, content = instruction_file
            prompt_parts.append(
                PromptPart(
                    kind="injection_note",
                    source=f"file:{source_path}",
                    content=content,
                )
            )

        if fallback_system_prompt and fallback_system_prompt.strip():
            prompt_parts.append(
                PromptPart(
                    kind="injection_note",
                    source="runtime:fallback_system_prompt",
                    content=fallback_system_prompt.strip(),
                )
            )

        if memory_enabled:
            conversation_block = self._memory_service.conversation_block(
                origin.session_id
            )
            if conversation_block:
                prompt_parts.append(
                    PromptPart(
                        kind="injection_note",
                        source="memory:conversation",
                        content=conversation_block,
                        section="custom",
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
            prompt_parts.extend(
                PromptPart(
                    kind="injection_note",
                    source=block.source,
                    content=block.content,
                    section="custom",
                )
                for block in module_blocks
            )

        if tools:
            prompt_parts.append(
                PromptPart(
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
        focus = (
            SnapshotNode(
                node_id=frame.active_topic_id,
                kind="topic",
                title=frame.active_topic_title,
                messages=tuple(messages),
            )
            if frame is not None
            else SnapshotNode(node_id=ROOT_TOPIC_ID, kind="topic", messages=tuple(messages))
        )
        return ContextSnapshot(
            origin=origin,
            target=target,
            prompt=tuple(prompt_parts),
            tools=canonical_tools,
            path=(focus,),
            graph=frame.parts if frame is not None else (),
            options=options or InferenceOptions(),
        )
