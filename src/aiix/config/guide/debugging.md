# Debugging and inspection

## Live browser viewers (local, token-protected)

| Show | Stop | Shows |
| --- | --- | --- |
| `/debug.context.show` | `/debug.context.stop` | each agent's full context: prompt, tools, conversation, context graph |
| `/debug.memory.show` | `/debug.memory.stop` | the active memory module's read-only view |
| `/debug.xlibrary.show` | `/debug.xlibrary.stop` | the document library |

## Dumps to files

- `/agent.dump_context <path>`: each agent's canonical context.
- `/agent.dump_model_context <path>`: the exact provider request bodies (nothing is
  sent).
- `/debug.context.dump [path]`: the canonical internal context.
- `/debug.dump_topic_context [path]`: the topic frame (topic sessions only).
- `/debug.history.dump [path]`: the conversation panel text.
- `/debug.dump [folder]`: session, config, and chat history bundled for a bug report.

The live context viewer and both agent context dumps apply the saved compaction
for each agent's current conversation or active topic.

## Replays

`/debug.make_replay <name>` turns the session into a deterministic replay case, and
`aiix --replay <path>` runs one in an isolated, read-only mock session.

## Diagnostics switches

- `cli.develop_mode` or `aiixc --log`: protocol trace in the CLI.
- `aiixc --log raw` shows the source and request signature for run replies,
  including `/compact`.
- `core.stream_activity`: backend activity streaming.

## Environment variables

`AIIX_HOME` (workspace), `AIIX_MODEL_BACKEND=mock` (no provider calls),
`AIIX_DISABLE_MODULES=1` (start without modules), `AIIX_THEME` (TUI theme).
