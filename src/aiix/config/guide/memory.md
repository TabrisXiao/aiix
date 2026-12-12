# Memory modules

AIIX starts with the `memory` module enabled. The workspace can run with memory
off or with one memory module. Change `config.json` with the user's agreement
and restart AIIX (see `configuration`).

- To turn it off, set `core.modules.memory.enabled` to `false`. Existing records
  and conversations remain on disk.
- To replace it, disable the current module and enable one installed memory
  module under `core.modules.<id>.enabled`. Enabling two causes a startup error.
- `core.agent.enable_memory` defaults to `true` for new sessions. Turning it off
  prevents memory use in that session, including delegated work.
- `--load_memory <path>` requires an active module that accepts a file path.
- The user can inspect the active viewer with `/debug.memory.show` (see
  `debugging`). Tools and storage depend on the selected module.
