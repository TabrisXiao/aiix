## Default module — memory

Sessions share `memory.json` in the workspace. Both frontends accept
`--load_memory <path>` to select a JSON file or a folder containing it. One
session holds the write lease. Other processes can read the file.

| Class | Contents | Capacity |
| --- | --- | --- |
| `system` | Facts about the matching machine and shell | 30 |
| `experience` | Reusable lessons from completed work | 50 |
| `terms` | The user's vocabulary | 100 |
| `key_info` | Decisions and details to keep | 50 |
| `behavior` | How to work with this user | 30 |
| `conversation` | Summaries of earlier conversations | 20 |

All classes default on. Set `enabled` and `capacity` under
`core.modules.memory.settings.<class>` and restart. In the same settings,
`model` defaults to the session model, `recall.enabled` defaults on,
`recall.max_tokens` defaults to 512 (estimated), `recall.threshold` to 0.32 and
`recall.rewrite_enabled` to false. `subagent_recall.enabled` controls task
matching, on by default, with `max_items` 8 and `filing_wait_ms` 500.

Set `topic_memory_max_items` in the same settings to limit references per
active topic (default 3). Session opening can use the model to refresh the
class index and fill missing item indexes. Optional rewriting can make one
extra model request for a context-dependent input. Children receive only
eligible subjects. Their rewrite excludes the main conversation.

System lessons match a local random host ID, shell and environment. Copying
the memory file alone leaves those lessons inactive on another computer.
Check scope and applicability in `/debug.memory.show`. To correct a lesson,
give the situation and a direct observation. Repeating recalled advice
cannot confirm it.

- Use automatic matches first. Use `memory_search` for a local keyword or ID
  lookup across the first four classes. Facts can be outdated.
- Use `memory_register` for a durable note. Filing happens in the background.
  Never store credentials. Behavior changes reach the prompt next session.
- Use `recall_context` with a conversation reference. The user approves the
  first read from each earlier session.
- Eligible local children receive matching lessons. Behavior preferences and
  conversation abstracts stay with the main agent.
