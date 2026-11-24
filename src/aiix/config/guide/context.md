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
- Topic-engine sessions (see `topics`) are not compacted yet, so a very long single
  topic can still stop at the limit.
- Detached jobs and finished subagents fold into a short line in your context once
  they are in the past, so delegating keeps your own context small.

To see exactly what you are given, the user can run `/debug.context.show` or
`/agent.dump_context <path>` (see `debugging`).
