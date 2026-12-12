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
Queue overflow evicts from
the tail. Recalling a system or experience lesson never promotes it.

## Filing

Only the main agent can call `memory_register`. Eligible local children can
append a `LESSONS` section to a successful final answer. Core strips it from
the parent report. Lines have the shape `- system | situation | observation`
or `- experience | situation | lesson`. Empty, failed, interrupted, yielded
and iteration-limited reports provide no lessons. There is no turn-end sweep.

A serial worker validates notes, ranks eligible neighbors locally and requests
one filing decision per nonempty batch. The model defaults to the session
model, with an optional `model` override. The worker checks identities, target
numbers, class, content and generated search fields. It supports add, update,
merge, drop, confirm and skip. Changes to existing lessons require corroboration
from recent user text or the reporting child's direct shell output. A whole
observation must match the lesson and identify its subject. A correction keeps
the situation and scope. Echoed commands, partial matches, quoted advice and
unrelated targets cannot authorize replacement. A stale item or
lost lease prevents the commit. A missing worker response can still preserve
a screened, explicit behavior or key information note.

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
missing indexes in background batches of up to 20. Valid results survive a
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
  queues, switches, capacities, lease and recent selection metadata. The bounded
  diagnostic history contains no query text. It is local to the process.

Run `scripts/test_memory_module.py` for replacement and resume, the remaining
`test_memory_*.py` scripts for storage, tools, reports and recall, and
`test_topic_attachments.py` and `test_subagent_context.py` for integration.
The offline comparison uses scripted responses. See the
[refactor plan](agent-refactor-plan.md) for the opt-in synthetic live pilot,
its cost and the limits of the measurements.
