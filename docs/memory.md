# AIIX memory

The official [memory module](../src/modules/memory/module.py) is enabled by
default. A workspace can disable it or select a replacement. See
[the integration contract](modules.md#memory-modules). There is no second
store or fallback service. A session with `enable_memory=false` skips memory
work in both engines and during delegation.

## Settings and persistence

Set `core.modules.memory.enabled` to false and restart to turn memory off.
Use `core.modules.memory.settings` for the following options. Legacy
`core.memory` class settings are translated before defaults are merged.
Explicit module values win. The next model preference save writes the
translated configuration. Previously saved sessions retain their own
`enable_memory` switch.

| Class | Default capacity | Fields and use |
| --- | ---: | --- |
| `system` | 30 | A situation and lesson for a matching host and shell |
| `experience` | 50 | A situation and a reusable lesson |
| `key_info` | 50 | A decision or detail, optionally when it applies |
| `terms` | 100 | A term, meaning and optional source reference |
| `behavior` | 30 | A preference for the main agent |
| `conversation` | 20 | A title, abstract and reference to an earlier stretch of conversation |

All six classes default on. Each has `enabled` and `capacity` settings.
The store reads the existing JSON object of class queues, newest first.
The default path is `<workspace>/memory.json`. Pass `--load_memory` a JSON
path or a folder to use its `memory.json`. Switching off never erases it.
Only the holder of the adjacent `.lock` file can write. Within one process
the most recently opened participating session holds the lease. A different
live process can read the file. Session-close bookkeeping checks the process
lease under the same lock as the write.

System records use a random host ID kept outside portable memory, under
`%LOCALAPPDATA%/aiix/host-id` on Windows or
`${XDG_STATE_HOME:-~/.local/state}/aiix/host-id` elsewhere. Scope also includes
the resolved shell and hashes of available WSL, virtual environment, Conda or
container identifiers. A missing or invalid identity disables system recall
and filing. Old hostname-based scopes and other environments remain on disk
and are excluded before ranking. Existing experience remains unscoped.

## Dates and importance

Items of the four searchable classes (`system`, `experience`, `key_info`,
`terms`) keep two days, without a time, beside the item in the file: `added`
(last added, updated or re-added) and `recalled` (last selected by automatic
recall, `memory_search`, subagent task matching or a topic's memory). Rendering
the whole `system` block or the class index lines, the search before an add and
the backfill change neither. Only the lease holder writes them, and they are
never rendered into a prompt. Importance is

```text
importance = max(-1.0 x days since recalled, -0.5 x days since added)
```

It is never positive, and higher is more important; an item added or recalled
today scores 0. Search orders results that clear the relevance threshold by
relevance plus `importance_weight` (default 0.01) x importance; the threshold
ignores importance. A full dated class removes its least important item; the
`behavior` and `conversation` queues still evict from the tail. Items written
before dates existed get today's `added` the first time the backfill sees them.
The `system` block lists lessons by importance.

## Filing

The agent that learns something names the change: `add` a new item, or
`update` / `drop` an item it was shown, by ID. Only the main agent can call
`memory_register` (`action`, `memory_class` for an add, `id` for an update or
drop, `subject` and `text`). Eligible local children append a `LESSONS` section
to a successful final answer, which core strips from the parent report:

```text
- add | <system|experience> | <situation> | <lesson>
- update | <ID> | <situation> | <lesson>
- drop | <ID>
```

Empty, failed, interrupted, yielded and iteration-limited reports provide no
lessons. There is no turn-end sweep.

A serial worker files each line on its own, in code:

1. Validate the class, switches, scope, content and secrets. A child may add,
   update or drop only `system` or `experience` items.
2. An `update` or `drop` needs an ID that agent was shown: for a child, one in
   its frozen memory blocks; for the main agent, one in a recall note, topic
   memory or `memory_search` result this session. Other IDs void the line.
   `update` and `drop` are then trusted. An update whose item is gone is filed
   as an add; a drop of a missing item does nothing.
3. Only an `add` is searched first. A stored item with the same key is the
   existing one: identical text refreshes it, other text updates it. Otherwise
   items sharing at least `duplicate_threshold` (default 0.5) of the shorter
   text's words are close hits; with none the item is added. Close hits go to
   one small model call per report, which answers *same* (refresh the stored
   item), *newer* (update it) or *different* (add). An unusable answer adds.
   Refreshing sets the stored item's `added` to today.
4. Commit under the write lease. An edit whose items changed since the worker
   read them, or whose new key collides with another item, is skipped alone.
   The viewer keeps the old text of each updated or dropped item.

Filing an `update`, `drop`, or an add with no close hit costs no model call. New
and updated items are stored without index words and are searchable on their
own text; a backfill runs after each filing. There is no merge and no evidence
gate: a duplicate worded too differently for the search stays until an agent
shown both updates one and drops the other, or it leaves a full class. The
model for memory calls defaults to the session model, with an optional `model`
override. Topic-fold candidates are always adds.

Conversation abstracts come from committed topic folds, the last active
topic or a summary of new messages at session end. A reference has the form
`session#topic` or `session@first..last`. Core requires approval before the
first read of each earlier session from the current session. The
`recall_context` tool returns a bounded transcript. Removing a session makes
its references unavailable.

## Retrieval and context

A single local ranker serves filing, search, topic activation, user input and
delegation. Optional per-item indexes hold keywords, aliases and a paraphrase.
Records without indexes are immediately searchable. The lease holder requests
missing indexes in background batches of up to 20, at session open and after
each filing. Valid results survive a
restart. On session open the worker requests one batch of concrete excerpts
for changed, eligible classes. It checks every returned subject against the
source. The first prompt freezes the class index for the session, using local
names when a refresh is unavailable or still running.

- `topic_memory_max_items` defaults to three. The default module chooses
  topic references and supplies the optional `candidate_memories` fold field.
  Existing engine settings migrate under `core.modules.memory.settings`.
- `memory_search` takes a query or item ID and optional class. Lookup uses no
  model call. It returns up to five results, with IDs and original display fields.
- `recall.enabled` defaults on. Applied human inputs can receive a historical
  note keyed to the message in the active node's module attachments. ACE adds it
  during projection. Repeated items and system lessons from a different scope
  are suppressed. The stored human message remains intact. Topic matches
  are resolved separately from IDs. Direct matching defaults to a threshold of
  0.32. `recall.max_tokens` defaults to 512, estimated at four characters per
  token. Whole items that exceed the budget are skipped.
- `recall.rewrite_enabled` defaults off. A context-dependent query can request
  a single rewrite even with partial matches. The worker sees eligible subject
  lines. Only main inputs include recent dialogue and prior eligible IDs.
  Merge up to three variants by item ID. After one second use direct hits.
- Local children get matching system lessons. With `subagent_recall.enabled`
  on, they also get task matches in terms and key information. Coders, operators
  and reviewers can additionally receive experience. The default `max_items`
  is eight. Children wait up to `filing_wait_ms` (500 by default) for prior
  reports from that session. Only committed items enter the snapshot. It stays
  fixed until child exit. Durable provenance contains item IDs and hashes.
  No behavior or conversation blocks go to children. Internet researchers
  receive no memory and cannot contribute lessons.
- `/debug.memory.show` displays the active viewer. The default viewer includes
  queues, switches, capacities, lease, each item's dates and importance, recent
  selection metadata and recent edits with the old text they replaced. The bounded
  diagnostic history contains no query text. It is local to the process.

Run `scripts/test_memory_module.py` for replacement and resume, the remaining
`test_memory_*.py` scripts for storage, tools, reports and recall, and
`test_topic_attachments.py` and `test_subagent_context.py` for integration.
The offline comparison uses scripted responses. See the
[refactor plan](agent-refactor-plan.md) for the opt-in synthetic live pilot,
its cost and the limits of the measurements.
