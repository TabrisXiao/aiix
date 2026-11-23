# Topic context engine

With `core.agent.engine` set to `topic_context_engine`, a session splits its
conversation into topics and shows the model only the active topic's thread, plus
an index of the other topics. It suits long sessions that move between subjects. The
engine is fixed when a session is created, so the change applies to new sessions
after a restart. The default is `normal_engine`.

Each user message is classified as continue, pivot, return, or rollback. A pivot or
return folds the old topic into a summary. Classifier failures fall back to
continue.

## Tools in topic sessions

- `context_expand(node_id, reason)`: read a folded topic's summary and thread.
- `topic_close(summary, ...)`: fold a finished topic and start a fresh one.
- `topic_return(topic_id, ...)`: resume an earlier topic.

When a transition happens, say so plainly in your reply so the user can correct it.

## Settings: core.engine.topic_context_engine

Main keys: `classifier_model` and `summarizer_model` (`null` uses the session
model; a cheaper model saves cost), `confidence_floor` (0.55), `rollback_horizon`
(3 turns), `index_max_entries` (24), `topic_summary_budget` (2400 chars),
`results_window_turns` (6), `subdivide_threshold_chars` (120000),
`expand_thread_budget_chars` (24000), and `prune` rules for old topics.

`/debug.dump_topic_context [path]` writes the current topic frame (see
`debugging`).
