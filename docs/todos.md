# Todos

Agreed work that is not implemented yet. Each entry says what was decided and
where it starts. Remove an entry when it ships, and update the docs it names.

## Topic graph skim (G11)

**Decided.** A topic-engine compaction, automatic (the converted context is over
the `core.context` limit) or manual (`/compact`), has two steps. The topic compact
is the plain engine's conversation compaction applied only to the topic content
expanded in the context, the ACTIVE topic's thread, stored per topic
(`compaction.<topic_id>`); it is built. The graph skim shortens the graph-rendered
context: the topic index, recent results, guidance, and topic memory.

**Now.** `TopicGraphSkimStage` runs second in `TOPIC_STAGES`
(`src/aiix/runtime/context_compaction.py`) and changes nothing, so a topic context
whose graph text alone is over the limit fails the turn with `ContextLimitExceeded`.

**To decide and build.** What the skim removes first (archived or low-score index
entries, older recent-result summaries), whether it is durable or recomputed per
inference given D7, and how it uses node scores (G14). Test:
`scripts/test_context_compaction.py`.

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
