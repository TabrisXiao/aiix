# Configuration

## Where things live

The workspace is `$AIIX_HOME` when set, otherwise `~/.aiix`
(`%USERPROFILE%\.aiix` on Windows). Check with `echo $env:AIIX_HOME` (PowerShell)
or `echo $AIIX_HOME` (POSIX shells).

```text
<workspace>/
  config.json        settings (this topic)
  sessions/          one JSON file per session, plus per-session temp/ folders
  temp/              scratch
  replays/           generated replay cases
  memory.json        shared memory file (see `memory`)
  modules/           installed external modules
  module_data/<id>/  each module's private data
```

## config.json sections

| Section | Holds |
| --- | --- |
| `core.agent` | defaults for new sessions (see `agent-settings`) |
| `core.models` | model catalog (see `models`) |
| `core.engine` | per-engine tuning (see `topics`) |
| `core.context` | context size limit and compaction (see `context`) |
| `core.modules.memory` | default memory module switch, classes and recall settings (see `memory`) |
| `core.shell` | shell confirmation and job timing (see `shell`) |
| `core.internet` | web access switch and limits (see `internet`) |
| `core.runtime` | concurrency and retention (see `capacity`) |
| `core.modules` | module `enabled` switches and `settings` (see `modules`) |
| `core.stream_activity` | backend activity streaming (see `debugging`) |
| `cli` | frontend: `develop_mode`, `setup.suppress_tool_output`, `setup.tool_call_policy` |
| `secrets` | names of credentials and whether the OS vault stores them (see `models`) |

The file is written from bundled defaults only when it is absent, so user edits
stay. On startup the backend layers `config.json.core` over its bundled defaults key
by key, so a partial `core` section is fine. Unknown keys are ignored.

`cli.setup.suppress_tool_output: true` (default) hides tool stdout/stderr chunks
from the display; tool start/finish lines remain.

Precedence, later wins: bundled defaults, `config.json`, environment variables
(such as `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`), launch flags.

## When a change takes effect

- `core.*` is read at startup. The user must restart AIIX (exit and relaunch).
- `core.agent.*` values are copied into a session when it is created. After a
  restart the new session gets the new values; a resumed old session keeps its own.
- `/model` applies at once to the current session and saves the new default.
- `/secret.set` applies at once.
- Enabling or disabling a module needs a restart.
- `/reinit` resets `config.json` to factory defaults (sessions are kept). It
  discards every user edit, so confirm with the user first.

## Changing a setting for the user

1. Find the key in the topic for that feature.
2. Tell the user the exact change (key, old value, new value) and get agreement.
3. Edit only that key with a shell command, keep the file valid JSON, and read it
   back. Prefer a small script (for example Python: `json.load`, change the key,
   `json.dump` with `indent=2`) over hand-written text replacement.
4. Tell the user to restart AIIX if the key is under `core`.

Never write API keys or other secrets into `config.json`, session files, or memory.
Ask the user to run `/secret.set <name> <value>` themselves (see `models`).
