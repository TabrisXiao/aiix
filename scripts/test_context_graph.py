"""Exercise context-graph records and the per-inference context snapshot."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from aiix.domain.context_graph import (
    PROMPT_NODE_ID,
    ContextEdge,
    ContextGraph,
    ContextNode,
    ContextNodeKind,
    ContextNodeKindRegistry,
    JobNode,
    JobOutcome,
    MemoryRef,
    ModuleNode,
    NodeAttachments,
    PromptNode,
    PromptPart,
    SubagentNode,
    SubagentOutcome,
    TopicNode,
    validate_transcript_references,
)
from aiix.domain.context_snapshot import ContextSnapshot, SnapshotNode
from aiix.domain.inference import (
    CanonicalMessage,
    CanonicalToolDefinition,
    InformationMetadata,
    InferenceOrigin,
    InferenceTarget,
)
from aiix.domain.topics import TopicDecision, TopicSegment, TopicSummary

AT = "2026-11-12T00:00:00Z"
TRANSCRIPT = ["m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8"]


def _header(node_id: str, container: str | None, status: str, **extra: Any) -> dict[str, Any]:
    return dict(
        node_id=node_id,
        title=extra.pop("title", node_id),
        abstract=extra.pop("abstract", ""),
        status=status,
        created_at=AT,
        updated_at=AT,
        container_id=container,
        **extra,
    )


def _sample_graph() -> ContextGraph:
    """Two topics (one subtopic), a job and a subagent under the focused topic."""

    graph = ContextGraph.seeded(at=AT, title="session")
    root = graph.root
    assert isinstance(root, PromptNode)
    root.fixed_parts.append(
        PromptPart(kind="behavior_guide", source="memory:behavior", content="Be brief.")
    )
    graph.nodes["top_1"] = TopicNode(
        **_header("top_1", PROMPT_NODE_ID, "folded"),
        origin="triage",
        segments=[TopicSegment("m1", "m2")],
        summary=TopicSummary(goal="g", approach="a", results="r", revision=1),
    )
    graph.nodes["top_2"] = TopicNode(
        **_header(
            "top_2",
            PROMPT_NODE_ID,
            "active",
            attachments=NodeAttachments(
                memory_refs=[MemoryRef("key_info", "build-cmd", 2)],
                tool_overlay=["shell", "job_status"],
            ),
        ),
        segments=[TopicSegment("m3", None)],
    )
    graph.nodes["top_3"] = TopicNode(**_header("top_3", "top_2", "folded"), origin="subdivide")
    graph.nodes["sig_job"] = JobNode(
        **_header("sig_job", "top_2", "completed"),
        command="pytest -q",
        anchor_info_id="m4",
        outcome=JobOutcome(exit_code=0, stdout_tail="12 passed", finished_at=AT),
    )
    graph.nodes["rt_child"] = SubagentNode(
        **_header("rt_child", "top_2", "completed"),
        anchor_info_id="m6",
        agent_area="software_engineering",
        outcome=SubagentOutcome(result="done", critical_steps=["edit"], confidence=0.8),
    )
    graph.focus_id = "top_2"
    graph.claims = {"m5": "sig_job", "m7": "rt_child"}
    graph.edges = [
        ContextEdge("top_2", "top_1", "relates_to", strength=0.4),
        ContextEdge("top_2", "sig_job", "depends_on"),
        ContextEdge("sig_job", "rt_other_graph", "handed_off_to"),
    ]
    graph.decisions = [TopicDecision(at=AT, action="pivot", target="top_2", folded="top_1")]
    graph.validate()
    return graph


def _expect_error(build: Callable[[], Any], fragment: str) -> None:
    try:
        build()
    except ValueError as error:
        assert fragment in str(error), f"{fragment!r} not in {error!s}"
    else:
        raise AssertionError(f"Expected a ValueError containing {fragment!r}.")


def _stored(graph: ContextGraph) -> dict[str, Any]:
    return json.loads(json.dumps(graph.to_dict()))


def _test_roundtrip() -> None:
    graph = _sample_graph()
    stored = _stored(graph)
    assert "attachments" not in stored["nodes"]["top_1"], "empty attachments are sparse"
    assert "node_id" not in stored["nodes"]["top_1"], "the map key is not repeated"
    restored = ContextGraph.from_dict(stored)
    assert _stored(restored) == stored
    assert restored.active_path() == [PROMPT_NODE_ID, "top_2"]
    assert [node.node_id for node in restored.children("top_2")] == [
        "top_3",
        "sig_job",
        "rt_child",
    ]
    assert restored.claimed_by("sig_job") == ["m5"]
    job = restored.nodes["sig_job"]
    assert isinstance(job, JobNode) and job.outcome is not None
    assert type(restored.nodes["top_1"]) is TopicNode
    assert [node.node_id for node in restored.topics()] == ["top_1", "top_2", "top_3"]
    assert job.outcome.exit_code == 0
    focus = restored.focus_node()
    assert focus is not None and focus.attachments.tool_overlay == ["shell", "job_status"]
    validate_transcript_references(restored, TRANSCRIPT)


def _test_subtopic_path() -> None:
    graph = _sample_graph()
    graph.nodes["top_2"].status = "folded"
    graph.nodes["top_2"].segments[-1].last_info_id = "m8"
    graph.nodes["top_3"].status = "active"
    graph.focus_id = "top_3"
    graph.validate()
    assert graph.active_path() == [PROMPT_NODE_ID, "top_2", "top_3"]


def _test_repairable_focus_loads() -> None:
    stored = _stored(_sample_graph())
    stored["focus_id"] = None
    stored["nodes"]["top_2"]["status"] = "folded"
    graph = ContextGraph.from_dict(stored)
    assert graph.focus_node() is None
    assert graph.active_path() == [PROMPT_NODE_ID]


def _mutated(mutate: Callable[[dict[str, Any]], None]) -> Callable[[], ContextGraph]:
    def build() -> ContextGraph:
        stored = copy.deepcopy(_stored(_sample_graph()))
        mutate(stored)
        return ContextGraph.from_dict(stored)

    return build


def _test_structural_rejections() -> None:
    nodes = lambda s: s["nodes"]  # noqa: E731 - terse mutation helpers

    _expect_error(_mutated(lambda s: nodes(s).pop(PROMPT_NODE_ID)), "prompt root")
    _expect_error(
        _mutated(lambda s: nodes(s)["top_3"].update(container_id=None)), "has no container"
    )
    _expect_error(
        _mutated(lambda s: nodes(s)["top_3"].update(container_id="ghost")),
        "missing container",
    )

    def cycle(stored: dict[str, Any]) -> None:
        nodes(stored)["top_2"]["container_id"] = "top_3"

    _expect_error(_mutated(cycle), "cycle")
    _expect_error(
        _mutated(lambda s: nodes(s)["sig_job"].update(container_id=PROMPT_NODE_ID)),
        "cannot be contained by a prompt",
    )
    _expect_error(
        _mutated(lambda s: nodes(s)["top_3"].update(container_id="sig_job")),
        "cannot be contained by a job",
    )

    def second_prompt(stored: dict[str, Any]) -> None:
        extra = copy.deepcopy(nodes(stored)[PROMPT_NODE_ID])
        extra["container_id"] = "top_2"
        nodes(stored)["prompt_2"] = extra

    _expect_error(_mutated(second_prompt), "prompt")
    _expect_error(_mutated(lambda s: nodes(s)["top_1"].update(kind="note")), "unsupported kind")
    _expect_error(
        _mutated(lambda s: nodes(s)["sig_job"].update(status="yielded")), "job status"
    )

    def two_active(stored: dict[str, Any]) -> None:
        nodes(stored)["top_1"]["status"] = "active"

    _expect_error(_mutated(two_active), "more than one active")

    def two_open(stored: dict[str, Any]) -> None:
        nodes(stored)["top_1"]["payload"]["segments"][-1]["last_info_id"] = None

    _expect_error(_mutated(two_open), "more than one open segment")

    def focus_elsewhere(stored: dict[str, Any]) -> None:
        stored["focus_id"] = "top_1"

    _expect_error(_mutated(focus_elsewhere), "is not its active topic")
    _expect_error(
        _mutated(lambda s: s.update(graph_version=9)),
        "Unsupported context graph version",
    )


def _test_edge_rules() -> None:
    _expect_error(lambda: ContextEdge("top_1", "top_2", "contains"), "container_id")
    _expect_error(lambda: ContextEdge("top_1", "top_1", "relates_to"), "own source")

    def add_edge(edge: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
        return lambda stored: stored["edges"].append(edge)

    _expect_error(
        _mutated(add_edge({"source": "top_2", "target": "ghost", "kind": "relates_to"})),
        "missing node",
    )
    _expect_error(
        _mutated(add_edge({"source": "sig_job", "target": "top_1", "kind": "subtask_of"})),
        "cannot start at a job",
    )
    _expect_error(
        _mutated(add_edge({"source": "top_2", "target": "top_1", "kind": "depends_on"})),
        "cannot end at a topic",
    )
    _expect_error(
        _mutated(add_edge({"source": "top_2", "target": "top_1", "kind": "relates_to"})),
        "Duplicate context edge",
    )


def _test_claim_rules() -> None:
    _expect_error(
        _mutated(lambda s: s["claims"].update({"m8": "top_2"})), "topic node cannot claim"
    )
    _expect_error(
        _mutated(lambda s: s["claims"].update({"m8": "ghost"})), "claimed by a missing node"
    )
    _expect_error(
        _mutated(lambda s: s["claims"].update({"m4": "sig_job"})), "its own anchor"
    )

    graph = _sample_graph()
    graph.claims["m6"] = "sig_job"  # the subagent's anchor
    _expect_error(lambda: validate_transcript_references(graph, TRANSCRIPT), "both claimed")
    graph = _sample_graph()
    graph.claims["m99"] = "sig_job"
    _expect_error(lambda: validate_transcript_references(graph, TRANSCRIPT), "unknown message")
    graph = _sample_graph()
    graph.nodes["top_1"].segments = [TopicSegment("m2", "m3")]
    _expect_error(lambda: validate_transcript_references(graph, TRANSCRIPT), "overlap")


def _test_memory_refs_are_topical() -> None:
    _expect_error(lambda: MemoryRef("behavior", "k"), "Unsupported node memory class")
    _expect_error(lambda: MemoryRef("conversation", "k"), "Unsupported node memory class")


def _test_module_kinds() -> None:
    stored = _stored(_sample_graph())
    stored["nodes"]["mod_1"] = {
        "kind": "module.workflow.step",
        "title": "step",
        "status": "whatever",
        "container_id": "top_2",
        "payload": {"opaque": [1, 2]},
    }
    # Disabled module: preserved verbatim, status not interpreted.
    graph = ContextGraph.from_dict(stored)
    node = graph.nodes["mod_1"]
    assert isinstance(node, ModuleNode) and node.kind == "module.workflow.step"
    assert _stored(graph)["nodes"]["mod_1"]["payload"] == {"opaque": [1, 2]}

    @dataclass(slots=True)
    class StepNode(ContextNode):
        KIND: ClassVar[str] = "module.workflow.step"
        STATUSES: ClassVar[frozenset[str]] = frozenset({"open", "done"})

        def payload_dict(self) -> dict[str, Any]:
            return {"opaque": [1, 2]}

    registry = ContextNodeKindRegistry()
    registry.register(ContextNodeKind(StepNode, frozenset({"topic"})))
    _expect_error(lambda: ContextGraph.from_dict(stored, kinds=registry), "step status")
    stored["nodes"]["mod_1"]["status"] = "open"
    loaded = ContextGraph.from_dict(stored, kinds=registry).nodes["mod_1"]
    assert isinstance(loaded, StepNode) and loaded.status == "open"

    _expect_error(
        lambda: registry.register(ContextNodeKind(TopicNode, frozenset({"topic"}))),
        "module.<module_id>.<kind>",
    )

    @dataclass(slots=True)
    class OtherNode(ContextNode):
        KIND: ClassVar[str] = "module.workflow.other"

    _expect_error(
        lambda: registry.register(ContextNodeKind(OtherNode, frozenset({"nowhere"}))),
        "unknown containers",
    )


def _snapshot(**overrides: Any) -> ContextSnapshot:
    fields: dict[str, Any] = dict(
        origin=InferenceOrigin(session_id="s", runtime_id="rt", agent_area="", workspace="."),
        target=InferenceTarget(model="m", adapter_type="mock", credential_name="k"),
        prompt=(
            PromptPart("working_area", "prompt:areas/x", "Area."),
            PromptPart("behavior_guide", "memory:behavior", "Remembered.", section="custom"),
        ),
        tools=(CanonicalToolDefinition("shell", "Run.", {"type": "object"}),),
        path=(
            SnapshotNode(
                "top_a",
                "topic",
                title="A",
                messages=(
                    CanonicalMessage(sys=InformationMetadata("m1"), role="user", content="hi"),
                ),
            ),
        ),
        graph=(PromptPart("topic_index", "topics:s", "OTHER TOPICS", section="graph"),),
    )
    fields.update(overrides)
    return ContextSnapshot(**fields)


def _test_snapshot_projection() -> None:
    snapshot = _snapshot()
    request = snapshot.project()
    # Graph parts follow every prompt part so the prompt prefix stays stable.
    assert request.system_prompt == "\n\n".join(["Area.", "Remembered.", "OTHER TOPICS"])
    assert [message.sys.info_id for message in request.messages] == ["m1"]
    assert [tool.name for tool in request.tools] == ["shell"]
    assert snapshot.focus.node_id == "top_a"
    stored = json.loads(json.dumps(snapshot.to_dict()))
    assert stored["path"][0]["messages"][0]["content"] == "hi"
    assert stored["prompt"][1]["section"] == "custom"
    assert stored["graph"][0]["section"] == "graph"


def _test_snapshot_rejections() -> None:
    _expect_error(lambda: _snapshot(path=()), "at least one path node")
    _expect_error(
        lambda: _snapshot(prompt=(PromptPart("topic_index", "topics:s", "x", section="graph"),)),
        "graph section",
    )
    _expect_error(lambda: _snapshot(graph=(PromptPart("note", "x", "y"),)), "only graph parts")
    message = CanonicalMessage(sys=InformationMetadata("m1"), role="user", content="hi")
    _expect_error(
        lambda: _snapshot(
            path=(
                SnapshotNode("top_a", "topic", messages=(message,)),
                SnapshotNode("top_b", "topic", messages=(message,)),
            )
        ),
        "information IDs must be unique",
    )
    _expect_error(lambda: SnapshotNode("prompt", "prompt"), "not a path node")
    _expect_error(lambda: SnapshotNode("top_a", "topic", level="open"), "fold level")
    _expect_error(lambda: PromptPart("k", "s", "c", section="other"), "section")


def main() -> int:
    _test_roundtrip()
    _test_subtopic_path()
    _test_repairable_focus_loads()
    _test_structural_rejections()
    _test_edge_rules()
    _test_claim_rules()
    _test_memory_refs_are_topical()
    _test_module_kinds()
    _test_snapshot_projection()
    _test_snapshot_rejections()
    print("context graph records, containment, edges, claims, module kinds, snapshot: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
