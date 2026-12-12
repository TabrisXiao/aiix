# Modules

Modules add optional features: tools, context, subagent areas, and runtimes. The official
`memory` module is on by default. Other modules start disabled. A disabled
module is never loaded.

## Enabling

- Command: `aiix-module enable <module_id>` (also `disable`, `list`, `install`,
  `uninstall`, and diagnostics; or `python -m aiix.modules.cli`).
- Or in `config.json`: `core.modules.<module_id>.enabled: true`, with options in
  `core.modules.<module_id>.settings`.
- Either way, restart AIIX.
- If a broken module stops startup: set `AIIX_DISABLE_MODULES=1`, start, then
  disable or repair it.

Official modules ship with the installation. External ones are installed under
`<workspace>/modules/<id>/`. Modules normally keep data under
`<workspace>/module_data/<id>/`. The default memory file lives in the workspace. Writing a module is covered by `docs/modules.md` in
the AIIX repository.

## Official modules

| Module | What it adds |
| --- | --- |
| `memory` | shared memory, automatic recall and scoped lessons (see `memory`) |
| `xlibrary` | a versioned library for the user's documents, run by a librarian subagent (see `xlibrary`) |
| `workflow` | a durable, revisioned task graph that feeds the main agent one node at a time, with its own graph and control tools |

`workflow` settings: `default_advance_mode` (`automatic`), `max_nodes` (100),
`max_audit_events` (500). After a restart an executing node is marked interrupted
and the workflow pauses until it is retried and resumed.

`/orchestrator.status` lists loaded modules and runtimes.
