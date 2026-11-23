# Context usage and limit

- The TUI status bar shows `ctx 45% (450k used, 550k left)`: the prompt tokens the
  provider reported for the last main-agent call, against the model's
  `core.models.<model>.context_window`. `/status` prints the same in the CLI.
- `core.context.limit_ratio` (0.9) or `core.context.limit_tokens` (`null`) set the
  size limit. Compaction above the limit is not implemented yet, so a very long
  session can stop at it. Suggest a new session, or the topic engine (see `topics`),
  for long work.
- Detached jobs and finished subagents fold into a short line in your context once
  they are in the past, so delegating keeps your own context small.

To see exactly what you are given, the user can run `/debug.context.show` or
`/agent.dump_context <path>` (see `debugging`).
