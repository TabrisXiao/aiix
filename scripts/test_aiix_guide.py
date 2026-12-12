"""Verify the two-level AIIX guide and the `aiix_guide` tool.

The index lists every topic once and every listed topic has a details page; the tool
returns the index by default, one topic on request, and refuses unknown or unsafe
ids. The main-agent-only tool surface is pinned in test_subagent_context.py
and test_interface_input.py.
"""

from __future__ import annotations

import re
from importlib import resources

from aiix.config.prompt_collection import PromptCollection
from aiix.runtime.guide_tool import (
    AIIX_GUIDE_NAME,
    execute_aiix_guide,
    list_guide_topics,
    read_guide_page,
)
from aiix.runtime.tool_registry import ToolExecutionContext


def _context() -> ToolExecutionContext:
    return ToolExecutionContext(signature="sig_guide")


def test_index_and_pages_agree() -> None:
    topics = list_guide_topics()
    assert topics, "the index lists no topics"
    assert len(topics) == len(set(topics)), "a topic is listed twice"
    guide_dir = resources.files("aiix.config").joinpath("guide")
    pages = sorted(
        entry.name[:-3]
        for entry in guide_dir.iterdir()
        if entry.name.endswith(".md") and entry.name != "index.md"
    )
    assert sorted(topics) == pages, (sorted(topics), pages)
    for topic in topics:
        text = read_guide_page(topic)
        assert text and text.startswith("# "), topic
        # Cross-references to other topics must resolve.
        for reference in re.findall(r"see `([a-z0-9-]+)`", text):
            assert reference in topics, f"{topic} refers to unknown topic {reference}"


def test_tool_returns_index_and_topics() -> None:
    result = execute_aiix_guide({}, _context())
    assert result.success and result.output["topic"] == "index"
    assert "Topic id" in str(result.output["content"])

    result = execute_aiix_guide({"topic": "Models "}, _context())
    assert result.success and result.output["topic"] == "models"
    assert "/secret.set" in str(result.output["content"])

    for bad in ("nope", "../index", "index.md", "Configuration/../x"):
        result = execute_aiix_guide({"topic": bad}, _context())
        assert not result.success, bad
        assert "models" in result.output["topics"], bad


def test_prompt_mentions_guide() -> None:
    text = PromptCollection().load_prompt("tools/main_agent")
    assert AIIX_GUIDE_NAME in text
    prompts = PromptCollection()
    for name in prompts.list_prompt_names():
        if name.startswith(("tools/", "subagents/")) and name != "tools/main_agent":
            assert AIIX_GUIDE_NAME not in prompts.load_prompt(name)


def main() -> None:
    test_index_and_pages_agree()
    test_tool_returns_index_and_topics()
    test_prompt_mentions_guide()
    print("aiix guide tests passed")


if __name__ == "__main__":
    main()
