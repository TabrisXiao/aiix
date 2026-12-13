# aiix

`aiix` is a local AI agent assistant. One in-process backend owns sessions, model
inference, tools, memory, runtime lifecycle and recovery. The Textual TUI (`aiix`)
and the plain CLI (`aiixc`) are thin frontends over it.

What it does:

- **A main agent that delegates.** The main agent plans and talks to you. Shell
  work, code changes, reviews and web research go to specialized subagents, so
  their detailed work stays out of the main context.
- **Durable shell jobs.** Commands run in the foreground or as detached jobs that
  survive a restart; you choose whether to recover or discard them.
- **Long-term memory.** The default `memory` module recalls relevant notes,
  lessons and terms for each message, and agents file what they learn.
- **Managed context.** Context is compacted automatically near the limit, or on
  demand with `/compact`. An optional topic engine splits long sessions by subject.
- **Optional modules.** A document library (`xlibrary`) and a task-graph
  `workflow` can be turned on; third-party modules plug in the same way.
- **Live viewers and replays** for inspecting exactly what each agent sees.

## Requirements

- Python `3.14+`
- an OpenAI or Anthropic API key
- optional: a Brave Search API key for web research

## Install

From the repository root:

```powershell
python -m pip install -e ".[tui]"
```

Add PDF and Word text extraction for the document library:

```powershell
python -m pip install -e ".[xlibrary]"
```

This installs four commands:

| Command | What it is |
| --- | --- |
| `aiix` | the Textual TUI (default frontend) |
| `aiixc` | the plain terminal CLI |
| `aiix-module` | enable, disable, list, install and diagnose feature modules |
| `aiix-xlibrary` | export and import document library archives |

## Quick start

Give a provider key through the environment, `--api_key`, or the `/secret.set`
command (keys are kept in the OS credential vault), then start AIIX:

```powershell
$env:OPENAI_API_KEY = "..."
$env:ANTHROPIC_API_KEY = "..."
aiix
```

Then pick a model with `/model`. Your workspace (sessions, `config.json`, memory,
module data) lives in `$AIIX_HOME`, or `~/.aiix` by default.

## Launch flags

| Frontend | Flag | Does |
| --- | --- | --- |
| both | `--api_key <key>` | use this key for the session |
| both | `--load_memory <path>` | use another memory file, or the `memory.json` in a folder |
| `aiix` | `--load` | pick a saved session to resume |
| `aiix` | `--replay <path>` | run a replay case in a read-only session (press `Q` to exit) |
| `aiixc` | `--log [raw]` | show formatted (or raw) protocol progress |
| `aiixc` | `--raw` | print structured JSON output |

## Commands

In the input line, plain text goes to the agent, `/name` is an AIIX command,
`!cmd` runs a local shell command, and `//` or `!!` sends text that starts with a
literal `/` or `!`. `/help` lists everything.

| Command | Does |
| --- | --- |
| `/status` | session, run, key and context status |
| `/stop` | interrupt the current run |
| `/compact` | compact the context now |
| `/model [name or number]` | list or select a model |
| `/secret.list`, `/secret.set <name> <value>`, `/secret.clear <name>` | manage credentials |
| `/tool.confirm <signature> approve\|reject [message]` | resolve a paused tool call |
| `/cost.today` | today's billed organization spend |
| `/reinit` | reset `config.json` to factory defaults |
| `/exit`, `/quit`, `/q` | quit |

Runtimes and storage: `/orchestrator.status`, `/runtime.list`,
`/runtime.status <id>`, `/runtime.cancel <id>`, `/runtime.instruction <id> <message>`,
`/runtime.watch [id|all]`, `/runtime.unwatch [id|all]`, `/temp.status`,
`/temp.cleanup`, and `/jobs.recover` for shell jobs an earlier run left unfinished.
Runtime commands are answered asynchronously; watching is opt-in.

Direct tool calls: `/core.list_tool_call` lists the tools, and
`/core.tool_call.<tool> ...` runs one outside the main transcript.

Debugging: `/debug.context.show`, `/debug.memory.show` and `/debug.xlibrary.show`
serve live read-only viewers on a local web page. `/debug.dump [folder]` bundles a
session for a bug report, and `/debug.make_replay <name>` turns a session into a
deterministic replay case.

## Models

`/model` selects one of the bundled models: `gpt-4.1-mini` (default),
`gpt-5.6-luna`, `gpt-5.6-sol`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-6-luna`,
`claude-sonnet-4-6`, `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`,
`claude-fable-5-1` and `claude-fable-5-2`.

Each model names its provider adapter and credential under `core.models` in
`config.json` (excerpt):

```json
"models": {
  "gpt-4.1-mini": {
    "adapter_type": "openai_chat_completion",
    "credential_name": "openai_api_key"
  },
  "gpt-6.1-sol": {
    "adapter_type": "openai_response",
    "credential_name": "openai_api_key"
  },
  "claude-opus-5-5": {
    "adapter_type": "anthropic",
    "credential_name": "claude_api_key",
    "context_window": 1000000
  }
}
```

Adapter names are strict: `openai_chat_completion`, `openai_response` or
`anthropic`. Provider keys stay in the frontend's OS vault and only in memory
inside the backend.

## Agents and delegation

The main agent does not run shell commands itself. It starts subagents with
`start_subagent` and keeps the controls for shell jobs:

| Subagent | Does |
| --- | --- |
| `coder` | changes code; the only area that can apply patches |
| `operator` | runs commands |
| `code_reviewer`, `explorer` | inspect files under a read-only guard |
| `internet_researcher` | web search and fetch (needs `brave_search_api_key`) |

The main context keeps a compact record of each delegation and its result; the
subagent's detailed work stays isolated. A subagent owns the detached jobs it
starts until it hands them back with `yield_control`. Reaching
`core.agent.max_iterations` is never a failure: the agent asks you for more
iterations, or hands a stuck subtask back to the main agent.

Side-effecting shell commands can require approval with
`core.shell.confirm_side_effecting` (off by default). Concurrency, admission and
retention limits live under `core.runtime`.

## Memory

The default `memory` module keeps one shared file per workspace,
`<workspace>/memory.json`, with six classes: `system` lessons tied to a host and
shell, `experience` lessons, `key_info`, `terms`, `behavior` preferences and past
`conversation` summaries.

- **Recall.** Each message gets a short note of matching items. Subagents get a
  frozen snapshot of matching memory before they start.
- **Filing.** The agent that learns something names the change: `add`, or
  `update` / `drop` of an item ID it was shown. An `add` is checked against stored
  items first, so a repeat refreshes the existing item instead of storing a
  duplicate.
- **Importance.** Items record the day they were last added and last recalled.
  Recently used items rank higher in search, and a full class drops its least
  important item.
- **One writer.** Only the session holding the write lease changes the file;
  others read it.

Configure classes and recall under `core.modules.memory.settings`. Set
`core.modules.memory.enabled` to `false` to turn memory off, or
`core.agent.enable_memory` to `false` for new sessions that should skip it. See
[memory](docs/memory.md) and [the module contract](docs/modules.md#memory-modules).

## Optional modules and engines

Modules other than `memory` start disabled. Enable one and restart:

```powershell
aiix-module enable xlibrary
```

- `xlibrary`: a versioned library for your documents, run by a librarian
  subagent.
- `workflow`: a durable, revisioned task graph that feeds the main agent one node
  at a time.

If a broken module stops startup, set `AIIX_DISABLE_MODULES=1`, start, and fix or
disable it.

Set `core.agent.engine` to `topic_context_engine` to give new sessions topic-based
context: the model sees the active topic's thread plus an index of folded topics.
The default is `normal_engine`.

## Contributing

Contributors and coding agents start with [AGENTS.md](AGENTS.md).

## More detail

- architecture: [docs/aiix.md](docs/aiix.md)
- glossary: [docs/glossary.md](docs/glossary.md)
- event communication contract:
  [docs/event-communication-contract.md](docs/event-communication-contract.md)
- interface protocol: [docs/interface-protocol.md](docs/interface-protocol.md)
- feature modules: [docs/modules.md](docs/modules.md)
- memory: [docs/memory.md](docs/memory.md)
- subagent system: [docs/subagent.md](docs/subagent.md)

## License

AIIX is licensed under the [Apache License, Version 2.0](LICENSE).
