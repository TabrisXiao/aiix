# Todos

Agreed work that is not implemented yet. Each entry says what was decided and
where it starts. Remove an entry when it ships, and update the docs it names.

## Topic-engine context compaction (G11)

**Decided.** Over the `core.context` limit the only remedy is compaction; the lens
never folds or demotes nodes by size. Linear conversations (plain sessions and every
subagent) are compacted automatically into the agent's `CompactionNode`
(`src/aiix/runtime/context_compaction.py`, `docs/aiix.md`).

**Now.** A topic-engine main agent (an inference with a topic frame) over the limit
raises `NotImplementedError` from `AgentRuntime._compact_context`. Folding already
keeps other topics out, so only the ACTIVE topic's thread and frame need shrinking.

**To decide and build.** How to compact the active topic's view: whether its
segments carry their own compaction, how that interacts with subdivision of an
oversized topic, and whether a topic's close summary can replace its compacted
stretch. Test: `scripts/test_context_compaction.py`.

## Subagent graph as the subagent node's subgraph

**Decided.** A child's graph stays on its own `AgentRecord`; the parent's
`SubagentNode` (id = child `runtime_id`) *links* to it as its subgraph instead of
copying it. Today `context_expand` returns only a glimpse (jobs, last reply) and
the viewer draws the child graph as a separate section.

**To build.** Resolve the link wherever the parent's graph is walked: the lens
view, `context_expand` on a subagent node, and the viewer, which nests the child's
nodes inside the subagent node, folded by default.

## Score on every context node (G14)

**Decided.** Score/ranking is a basic property of every node, not only of topics
or edges. Today `relates_to` edge strength and decay exist for topics only.

**To build.** Move the score onto `ContextNode`; raise it on use (focus, polls,
references, `context_expand`) and decay it per turn. It orders and ranks nodes; it
never folds by size (see compaction above).

## Nested subdivision (G15)

**Decided.** Subdivided topics are contained by the topic they split from, not
flat siblings linked by structural `subtask_of` edges. A subgraph is folded by
default and shown only when it is ACTIVE (on the active path) or expanded. The
same rule covers a subagent node's linked subgraph.

**To build.** Set `container_id` to the parent topic on subdivision; switch topic
expansion and archival from structural edges to containment and drop the
structural edges; update the lens view and the viewer layout.
