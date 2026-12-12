"""Deterministic topic replay from the recorded decision log (§11.6).

Classifier, summarizer, and subdivider calls all route through
`complete_for_session`, so a replay gateway already intercepts them — but
scripting them per turn would make every topic-mode replay case brittle. `D6` pays
off instead: `context_graph.decisions` *is* the transcript of stage 1, so replay reads it
back rather than re-running inference, and a recorded session's transitions
reproduce exactly with no extra actor queues.

The script answers at the prompt boundary, which is where the replay gateway sits.
It identifies which internal stage is asking by comparing the assembled system
prompt against the bundled `internal/topic_*` assets, so nothing has to be encoded
into the prompts themselves.
"""

from __future__ import annotations

import json
import re
from typing import Any

from aiix.config.prompt_collection import PromptCollection
from aiix.domain.context_graph import ContextGraph, TopicNode
from aiix.domain.topics import TopicDecision

_TOPIC_PROMPTS = ("internal/topic_router", "internal/topic_close", "internal/topic_subdivide")
_TITLE_PATTERN = re.compile(r"^Topic:\s*(.+)$", re.MULTILINE)


class TopicReplayScript:
    """Answer the internal topic stages from one recorded `context_graph` section."""

    def __init__(
        self,
        context_graph: dict[str, Any] | None,
        prompt_collection: PromptCollection | None = None,
    ) -> None:
        """Index the recorded graph and load the prompts that identify each stage."""

        prompts = prompt_collection or PromptCollection()
        self._prompts = {
            name: prompts.load_prompt(name).strip() for name in _TOPIC_PROMPTS
        }
        self._state = (
            ContextGraph.from_dict(context_graph)
            if isinstance(context_graph, dict) and context_graph
            else None
        )
        self._turn_decisions: list[TopicDecision] = []
        self._partitions: dict[str, dict[str, Any]] = {}
        if self._state is not None:
            for decision in self._state.decisions:
                if decision.action == "subdivide":
                    if decision.partition:
                        parent = str(decision.partition.get("parent", ""))
                        if parent:
                            self._partitions[parent] = decision.partition
                    continue
                if decision.source == "policy":
                    # A policy continue costs no inference, so replay never sees a
                    # call for it and must not consume a scripted answer either.
                    continue
                self._turn_decisions.append(decision)
        self._cursor = 0

    @property
    def enabled(self) -> bool:
        """Return whether this replay carries a recorded topic graph."""

        return self._state is not None

    def stage_for(self, system_prompt: str | None) -> str | None:
        """Return which internal topic stage a system prompt belongs to."""

        if not system_prompt:
            return None
        normalized = system_prompt.strip()
        for name, text in self._prompts.items():
            if normalized == text or (
                name == "internal/topic_close" and normalized.startswith(text + "\n")
            ):
                return name
        return None

    def respond(self, stage: str, user_prompt: str) -> str:
        """Return the recorded strict-JSON answer for one internal stage."""

        if stage == "internal/topic_router":
            return json.dumps(self._router_payload())
        if stage == "internal/topic_close":
            return json.dumps(self._close_payload(user_prompt))
        return json.dumps(self._subdivide_payload(user_prompt))

    # -- Stage payloads --------------------------------------------------------

    def _router_payload(self) -> dict[str, Any]:
        """Return the next recorded stage-1 outcome as router JSON."""

        decision = None
        if self._cursor < len(self._turn_decisions):
            decision = self._turn_decisions[self._cursor]
            self._cursor += 1
        if decision is None:
            return {"action": "continue", "confidence": 1.0}
        if decision.action == "pivot":
            node = self._node(decision.target)
            return {
                "action": "pivot",
                "new_topic": {
                    "title": node.title if node is not None else "Recorded topic",
                    "abstract": node.abstract if node is not None else "",
                },
                "related": [
                    {
                        "topic_id": str(item.get("target", "")),
                        "kind": str(item.get("kind", "relates_to")),
                    }
                    for item in decision.related
                ],
                "confidence": max(decision.confidence, 1.0),
            }
        if decision.action in {"return", "rollback"}:
            return {
                "action": decision.action,
                "target_topic_id": decision.target,
                "salvage": True,
                # The recorded run already cleared the floor and the rollback
                # horizon; replaying its own confidence would let a boundary case
                # be downgraded on the way back in.
                "confidence": 1.0,
            }
        return {"action": "continue", "confidence": decision.confidence}

    def _close_payload(self, user_prompt: str) -> dict[str, Any]:
        """Return the recorded summary of the topic named in the close prompt."""

        node = self._node_by_title(user_prompt)
        if node is None:
            return {"goal": "", "approach": "", "results": "", "completion": "in_progress"}
        return {
            "goal": node.summary.goal,
            "approach": node.summary.approach,
            "results": node.summary.results,
            "abstract": node.abstract,
            "completion": node.completion,
            "exclusion_note": node.exclusion_note,
            "_fold_extensions": {
                owner: next((values[k] for k in reversed(values) if k.startswith("fold:")), {})
                for owner, values in node.attachments.modules.items()
            },
        }

    def _subdivide_payload(self, user_prompt: str) -> dict[str, Any]:
        """Return the recorded partition for the topic named in the prompt."""

        node = self._node_by_title(user_prompt)
        partition = self._partitions.get(node.node_id) if node is not None else None
        if not partition:
            return {"children": [], "resume_child_id": "", "parent_abstract": ""}
        return {
            "children": [
                {
                    "child_id": str(child.get("topic_id") or child.get("label", "")),
                    "title": str(child.get("title", "")),
                    "abstract": str(child.get("abstract", "")),
                    "first_info_id": str(child.get("first_info_id", "")),
                    "last_info_id": str(child.get("last_info_id", "")),
                }
                for child in partition.get("children", [])
                if isinstance(child, dict)
            ],
            "resume_child_id": str(partition.get("resume_child_id", "")),
            "parent_abstract": str(partition.get("parent_abstract", "")),
        }

    # -- Lookups ---------------------------------------------------------------

    def _node(self, topic_id: str | None) -> TopicNode | None:
        """Return one recorded node by id."""

        if self._state is None or not topic_id:
            return None
        return self._state.topic(topic_id)

    def _node_by_title(self, user_prompt: str) -> TopicNode | None:
        """Return the recorded node whose title heads this stage's prompt.

        Both fold-time prompts open with `Topic: <title>`, and titles come from the
        same recording, so this resolves without threading an id through a contract
        that exists to carry prose.
        """

        if self._state is None:
            return None
        match = _TITLE_PATTERN.search(user_prompt)
        if not match:
            return None
        title = match.group(1).strip()
        for node in self._state.topics():
            if node.title == title:
                return node
        return None
