# Context usage and limit

- The TUI status bar shows `ctx 45% (450k used, 550k left)`: the prompt tokens the
  provider reported for the last main-agent call, against the model's
  `core.models.<model>.context_window`. `/status` prints the same in the CLI.
- `core.context.limit_ratio` (0.9) or `core.context.limit_tokens` (`null`) set the
  size limit. When your context would go over it, AIIX compacts it automatically
  (status `compacting context...`) down to `core.context.compaction_target_ratio`
  (0.6) of the limit: old tool results longer than 600 characters become short
  summaries, then the oldest turns become one summary shown at the top of your
  context as CONVERSATION SUMMARY. The session's own model writes the summaries.
  Details only in the summary are gone from your context; rerun a tool to see its
  full output again. Changes take effect on restart.
- The user can also type `/compact` between turns to compact now, whatever the
  size: everything before the latest exchange becomes the summary. It is refused
  while a run is active, and says "Nothing to compact yet." when there is no
  earlier exchange.
  Messages sent during compaction run afterward. `/stop` can interrupt it
  at the next checkpoint, including after an in-flight summarizer call returns.
- Topic-engine sessions (see `topics`) compact only the active topic's own
  conversation, the same way, kept per topic; folded topics are left as they are.
  When the conversation still exceeds the target, AIIX shortens the displayed
  topic results, index, attached memory and transition guidance, in that order.
  The stored topics keep their full content. Use `context_expand` with a topic
  ID to read its details.
- Detached jobs and finished subagents fold into a short line in your context once
  they are in the past, so delegating keeps your own context small.

To see exactly what you are given, the user can run `/debug.context.show` or
`/agent.dump_context <path>` (see `debugging`).
