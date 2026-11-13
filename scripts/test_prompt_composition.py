"""Verify structured area-based prompt production and nested prompt assets."""

from __future__ import annotations

import tempfile
from pathlib import Path

from aiix.config.agent_areas import (
    MAIN_AGENT_AUDIENCE,
    SUBAGENT_AUDIENCE,
    AgentAreaRegistry,
)
from aiix.config.prompt_collection import PromptCollection, PromptCollectionError
from aiix.domain.context_graph import PromptPart
from aiix.domain.inference import (
    CanonicalMessage,
    InformationMetadata,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.runtime.agentic_context_engineering import AgenticContextEngineer
from aiix.runtime.tool_registry import ToolDefinition


class _Memory:
    def behavior_block(self, session_id: str) -> str:
        return f"Remembered behavior for {session_id}."

    def conversation_block(self, session_id: str) -> str:
        return f"Recent conversations before {session_id}."


class _Modules:
    def contribute_context(self, request):
        _ = request
        return (
            PromptPart(
                kind="module_policy",
                source="module:demo",
                content="Module regulation.",
            ),
        )


def _target() -> InferenceTarget:
    return InferenceTarget(
        model="mock",
        adapter_type="mock",
        credential_name="mock",
    )


def _message() -> CanonicalMessage:
    return CanonicalMessage(
        sys=InformationMetadata(info_id="info_prompt_test"),
        role="user",
        content="Review this change.",
    )


def _tool() -> ToolDefinition:
    return ToolDefinition(
        name="example_tool",
        description="Example.",
        input_schema={"type": "object", "properties": {}},
    )


def main() -> int:
    prompts = PromptCollection()
    names = prompts.list_prompt_names()
    assert "areas/code_review" in names
    assert "behaviors/main_agent" in names
    assert "tools/subagent" in names
    for name in names:
        assert "you are" not in prompts.load_prompt(name).casefold(), name
    for unsafe in ("../secret", "/absolute", "areas//general"):
        try:
            prompts.load_prompt(unsafe)
        except PromptCollectionError:
            pass
        else:
            raise AssertionError(f"unsafe prompt name was accepted: {unsafe}")

    areas = AgentAreaRegistry(prompts)
    assert areas.get_area("code_review", MAIN_AGENT_AUDIENCE).name == "code_review"
    assert areas.get_area("code_review", SUBAGENT_AUDIENCE).summary_budget == 6000
    assert [area.name for area in areas.list_areas(SUBAGENT_AUDIENCE)] == [
        "software_engineering",
        "code_review",
        "internet_research",
    ]

    engineer = AgenticContextEngineer(
        prompt_collection=prompts,
        area_registry=areas,
        memory_service=_Memory(),
        module_manager=_Modules(),
    )

    # `instruction_prompt` is a path: its file is read and appended to the system
    # prompt, and the block records the file it came from.
    instruction_dir = Path(tempfile.mkdtemp())
    instruction_file = instruction_dir / "house_rules.md"
    instruction_file.write_text("User regulation.", encoding="utf-8")
    main_context = engineer.prepare_context(
        origin=InferenceOrigin(
            session_id="sess_prompt",
            runtime_id="runtime_main",
            agent_area="code_review",
            workspace=".",
        ),
        target=_target(),
        messages=[_message()],
        tools=[_tool()],
        session_config={
            "agent_area": "code_review",
            "instruction_prompt": str(instruction_file),
            "enable_memory": True,
        },
    )
    # The prompt node's three parts: instructions, custom content, and the tool
    # ceiling. Memory and module context are custom; nothing is graph-rendered.
    assert [part.section for part in main_context.prompt] == [
        "instructions",
        "instructions",
        "instructions",
        "custom",
        "instructions",
        "custom",
        "custom",
        "instructions",
    ]
    assert main_context.graph == ()
    assert [tool.name for tool in main_context.tools] == ["example_tool"]
    assert [node.node_id for node in main_context.path] == ["top_root"]
    assert [block.kind for block in main_context.system_parts()] == [
        "working_area",
        "behavior_guide",
        "behavior_guide",
        "behavior_guide",
        "injection_note",
        "injection_note",
        "injection_note",
        "tool_instructions",
    ]
    assert [block.source for block in main_context.system_parts()] == [
        "prompt:areas/code_review",
        "prompt:behaviors/main_agent",
        "prompt:behaviors/memory",
        "memory:behavior",
        f"file:{instruction_file}",
        "memory:conversation",
        "module:demo",
        "prompt:tools/main_agent",
    ]
    assert "static analysis" in main_context.project().system_prompt.casefold()

    subagent_context = engineer.prepare_context(
        origin=InferenceOrigin(
            session_id="sess_prompt",
            runtime_id="runtime_child",
            agent_area="software_engineering",
            workspace=".",
            parent_runtime_id="runtime_main",
        ),
        target=_target(),
        messages=[_message()],
        tools=[_tool()],
        session_config={
            "agent_area": "software_engineering",
            "enable_memory": False,
        },
    )
    assert subagent_context.system_parts()[0].source == (
        "prompt:areas/software_engineering"
    )
    assert subagent_context.system_parts()[1].source == "prompt:behaviors/subagent"
    assert subagent_context.system_parts()[-1].source == "prompt:tools/subagent"
    assert "CRITICAL STEPS:" in subagent_context.project().system_prompt

    print("nested prompt assets and traversal validation: ok")
    print("area, behavior, injection, and tool ordering: ok")
    print("main/subagent prompt recipes and persona removal: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
