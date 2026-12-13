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
`importance_weight` (default 0.01) sets how much importance adds to a search
score, and `duplicate_threshold` (default 0.5, the share of shared words) sets
when an `add` is checked against a stored item.

Items of the first four classes keep two days: `added` (added, updated or
re-added) and `recalled` (selected by a search). Importance is
`max(-1 x days since recalled, -0.5 x days since added)`, never positive. It
orders relevant search results, and a full class removes its least important
item.

Set `topic_memory_max_items` in the same settings to limit references per
active topic (default 3). Session opening can use the model to refresh the
class index and fill missing item indexes. Optional rewriting can make one
extra model request for a context-dependent input. Children receive only
eligible subjects. Their rewrite excludes the main conversation.

System lessons match a local random host ID, shell and environment. Copying
the memory file alone leaves those lessons inactive on another computer.
Check scope, dates, importance and recent edits in `/debug.memory.show`; it
keeps the old text of each updated or dropped item.

- Use automatic matches first. Use `memory_search` for a local keyword or ID
  lookup across the first four classes. Facts can be outdated.
- Use `memory_register` with `action` `add` (`memory_class`, `subject`,
  `text`), or `update` / `drop` with the `id` of an item you were shown. Filing
  happens in the background with no model call, except one small check when an
  `add` closely matches a stored item; a repeat refreshes that item instead of
  storing it twice. Never store credentials. Behavior changes reach the prompt
  next session.
- Subagents report lessons the same way, in a LESSONS section of their final
  answer, using the IDs in their memory blocks.
- Use `recall_context` with a conversation reference. The user approves the
  first read from each earlier session.
- Eligible local children receive matching lessons. Behavior preferences and
  conversation abstracts stay with the main agent.
