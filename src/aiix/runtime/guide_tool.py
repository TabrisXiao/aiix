"""The `aiix_guide` tool: AIIX's own two-level user guide, loaded on demand.

The guide tells the main agent what AIIX can do and how it is configured, so it can
answer "can AIIX do X?" and "how do I set Y?" from the source of truth instead of
guessing. Only this tool's one-line definition is in every inference. The guide
itself stays out of the prompt until the agent asks:

- no `topic` returns the index (`config/guide/index.md`): one table row per topic;
- a `topic` id returns that topic's details (`config/guide/<topic>.md`).

It is an ordinary read-only `local` tool executed through the shared shell runtime.
"""

from __future__ import annotations

import re
from importlib import resources

from aiix.runtime.tool_registry import ToolDefinition, ToolExecutionContext, ToolResult

AIIX_GUIDE_NAME = "aiix_guide"
GUIDE_PACKAGE = "aiix.config"
GUIDE_DIRECTORY = "guide"
INDEX_NAME = "index"
# Topic ids are file stems: lowercase words joined by '-'. Anything else is refused
# before it reaches the filesystem.
_TOPIC_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# An index row names its topic as the first cell: | `topic-id` | ...
_INDEX_ROW = re.compile(r"^\|\s*`([a-z0-9-]+)`\s*\|", re.M)

AIIX_GUIDE_DEFINITION = ToolDefinition(
    name=AIIX_GUIDE_NAME,
    description=(
        "Read AIIX's own guide: what this application can do and how to configure "
        "it (models, keys, memory, shell, subagents, modules, commands, settings). "
        "Call with no topic for the index, then with a topic id from it for details. "
        "Use it when the user asks about AIIX itself, or wants something AIIX may "
        "support, before saying it cannot be done or changing configuration."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "topic": {
                "type": "string",
                "description": "Topic id from the index. Omit to read the index.",
            },
        },
    },
    concurrency_class="parallel",
)


def _guide_root():
    return resources.files(GUIDE_PACKAGE).joinpath(GUIDE_DIRECTORY)


def read_guide_page(name: str) -> str | None:
    """Return one guide page's text, or None when it does not exist."""

    if not _TOPIC_PATTERN.match(name):
        return None
    resource = _guide_root().joinpath(f"{name}.md")
    if not resource.is_file():
        return None
    return resource.read_text(encoding="utf-8").strip()


def list_guide_topics() -> list[str]:
    """Return the topic ids the index lists, in index order."""

    index = read_guide_page(INDEX_NAME) or ""
    return _INDEX_ROW.findall(index)


def execute_aiix_guide(
    payload: dict[str, object],
    context: ToolExecutionContext,
    *, memory_guide: str | None = None,
) -> ToolResult:
    """Return the guide index, or one topic's details."""

    _ = context
    raw_topic = payload.get("topic")
    topic = str(raw_topic).strip().lower() if raw_topic is not None else ""
    if not topic or topic == INDEX_NAME:
        text = read_guide_page(INDEX_NAME)
        if text is None:
            return ToolResult(
                tool_name=AIIX_GUIDE_NAME,
                success=False,
                error="The AIIX guide index is missing from this installation.",
            )
        return ToolResult(
            tool_name=AIIX_GUIDE_NAME,
            success=True,
            output={"topic": INDEX_NAME, "content": text},
        )
    topics = list_guide_topics()
    text = read_guide_page(topic) if topic in topics else None
    if topic == "memory" and text and memory_guide is not None:
        text += "\n\n" + (memory_guide or "No memory help is supplied by the active configuration.")
    if text is None:
        return ToolResult(
            tool_name=AIIX_GUIDE_NAME,
            success=False,
            output={"topics": topics},
            error=f"Unknown guide topic: {topic}. Use one of the listed topic ids.",
        )
    return ToolResult(
        tool_name=AIIX_GUIDE_NAME,
        success=True,
        output={"topic": topic, "content": text},
    )
