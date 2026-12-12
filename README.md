# aiix

`aiix` is a local AI agent assistant. One in-process backend owns sessions, model inference, tools, and recovery; the Textual TUI (`aiix`) and the plain CLI (`aiixc`) are thin frontends over it.

## Requirements

- Python `3.14+`
- optional: an OpenAI or Anthropic API key for real model calls

## Install

From the repo root, install the TUI extra for the default `aiix` command:

```powershell
python -m pip install -e ".[tui]"
```

After install, start the TUI with:

```powershell
aiix
```

The plain CLI remains available as:

```powershell
aiixc
```

## Main Ways To Run

### Textual TUI

Start the installed TUI:

```powershell
aiix
```

Resume an existing session:

```powershell
aiix --load
```

Run a generated workflow replay automatically in the TUI:

```powershell
aiix --replay .\tests\replays\<test_name>.json
```

Replay mode uses the scripted mock agent, needs no provider credential, and leaves
the completed transcript open read-only for inspection. Press `Q` to exit it.

The default `memory` module shares a file across sessions at `<workspace>/memory.json` by
default. Load a different memory file, or the `memory.json` inside a folder, with
`--load_memory` (both `aiix` and `aiixc` accept it):

```powershell
aiix --load_memory .\memories\work.json
```

The default module offers automatic recall, memory tools and environment-scoped
lessons. It reads six queues from the portable file. Only the session with the
write lease can update them. Configure the classes and recall limits under
`core.modules.memory.settings` in `config.json`.

To disable memory, set `core.modules.memory.enabled` to false and restart.
To replace it, also enable a different installed memory module. Set
`core.agent.enable_memory` to false for new sessions that should skip memory.
See [memory](docs/memory.md) and [the module contract](docs/modules.md#memory-modules).

### Interactive CLI

Start the installed CLI:

```powershell
aiixc
```

Use formatted protocol logs:

```powershell
aiixc --log
```

Use raw protocol logs:

```powershell
aiixc --log raw
```

Override the API key for the current session:

```powershell
aiixc --api_key=YOUR_API_KEY
```

Provider keys can also be supplied through the standard environment variables:

```powershell
$env:OPENAI_API_KEY="..."
$env:ANTHROPIC_API_KEY="..."
```

Use `/model` to select a bundled model: `gpt-4.1-mini`, `gpt-5.6-luna`,
`gpt-5.6-sol`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-6-luna`, `claude-sonnet-4-6`,
`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-fable-5-1`, or `claude-fable-5-2`. Manage credentials with `/secret`, `/secret.list`,
`/secret.set <item_name> <value>`, and `/secret.clear <item_name>`. Overwrites
and clears use a frontend confirmation continuation. An `/api` command
is not supported.

Runtime inspection and control is available from both frontends:

```text
/runtime.list
/runtime.status <runtime_id>
/runtime.cancel <runtime_id>
/runtime.instruction <runtime_id> <message>
/runtime.watch [runtime_id|all]
/runtime.unwatch [runtime_id|all]
/tool.confirm <signature> <approve|reject> [message]
```

These commands use the typed gateway asynchronously, so the command is
acknowledged immediately and its correlated result renders when the orchestrator
answers. Watching is opt-in; ordinary chat does not print every internal runtime
transition.

Each model selects its provider protocol through `core.models` in `config.json`.
The bundled defaults keep GPT-4.1 mini on Chat Completions and use the Responses
API for the GPT-5.6 and GPT-6 families (excerpt):

```json
"models": {
  "gpt-4.1-mini": {
    "adapter_type": "openai_chat_completion",
    "credential_name": "openai_api_key"
  },
  "gpt-5.6-luna": {
    "adapter_type": "openai_response",
    "credential_name": "openai_api_key"
  },
  "gpt-6.1-sol": {
    "adapter_type": "openai_response",
    "credential_name": "openai_api_key"
  },
  "claude-opus-5-5": {
    "adapter_type": "anthropic",
    "credential_name": "claude_api_key"
  }
}
```

Adapter names are strict. Use `openai_chat_completion`, `openai_response`, or
`anthropic`; unknown or retired names are rejected.

## Mock Backend Mode

For local testing without a live provider call, enable the mock backend.

Set `AIIX_MODEL_BACKEND=mock` in your shell, then run:

```powershell
aiixc --log
```

## Useful Test And Demo Scripts

### Basic Smoke Test

Runs a backend-level framed `stdio` smoke test:

```powershell
python scripts\smoke_stdio.py
```

### CLI Stream Test

Verifies that the CLI shows streamed tool stdout/stderr from the mock backend:

```powershell
python scripts\test_cli_mock_stream.py
```

### Demo Conversation

Runs a reproducible inspection demo that asks for the Python version, triggers a mock shell tool call, and prints the formatted log plus final assistant reply:

```powershell
python scripts\demo_cli_python_version.py
```

### LLM Request Payload Demo

Prints the JSON payloads that the backend would send to the OpenAI API for a
tool-calling Python-version example:

```powershell
python scripts\demo_llm_request_payload.py
```

### Anthropic Gateway Test

Verifies Claude message, tool-call, tool-result, environment-key, and usage
translation without making a live API request:

```powershell
python scripts\test_anthropic_gateway.py
```

### Subagent Context Test

Drives one delegated coding task against the mock backend and prints what the
major agent's model context looks like versus the subagent's, then asserts the
subagent's detailed work never leaks into the major context:

```powershell
python scripts\test_subagent_context.py
```

## Current CLI Behavior

- `aiix>` is the assistant reply.
- `sys>` is a subdued system notice for tool execution in normal chat mode.
- `--log` shows formatted protocol progress for inspection.
- `--log raw` shows raw protocol payloads.
- `/model` lists configured model backends and lets the user select one by number
  or name for the active session.

## Project Notes

- CLI transport is currently an in-process typed `EventBus`
- filesystem storage is the current default
- provider keys use the OS credential vault on the frontend side and remain
  in-memory only inside the backend
- new sessions include a backend-generated runtime environment heads-up message for the model
- the coding agent inspects and executes with `shell_command` and makes
  structured, workspace-scoped file edits with `apply_patch`
- the main agent delegates commands with `start_subagent` and keeps shell-job
  controls. A `coder` can patch, an `operator` runs commands, a `code_reviewer`
  or `explorer` inspects files, and an `internet_researcher` handles web research
- the shared shell runtime owns foreground commands and detached jobs.
  A detached job returns its signature. The child owns its completion until
  it explicitly hands it off with `yield_control`
- `/runtime.*` commands expose session-scoped live/durable status, safe
  cancellation, Agent Runtime instructions, and opt-in lifecycle updates
- `core.runtime` configures bounded global/session/child runtime admission,
  operation/tool/provider limits, admission waiting, and RuntimeObject mailbox
  sizes; overload is returned explicitly before a worker or artifact is created
- `core.runtime.retention` configures terminal-record age/count retention and
  inactive operation/job artifact age/byte quotas; active work is always retained
  and protected quota excess is reported through backend health
- `/core.list_tool_call` lists every implemented core tool, and
  `/core.tool_call.<tool_name> ...` executes any of those tools while persisting
  operational history outside the main transcript
- substantive software-engineering and code-review work can be delegated by working
  area; the main context keeps a compact task-name/agent-ID delegation record plus
  the critical steps and result while detailed subagent work remains isolated
- tool-call confirmation uses a backend-owned durable pause/resume broker;
  `ShellCommandPolicy` classifies read-only shell commands so they run directly,
  and `core.shell.confirm_side_effecting` opts side-effecting shell calls into
  approval (off by default)

## More Design Detail

- architecture: [docs/aiix.md](docs/aiix.md)
- glossary: [docs/glossary.md](docs/glossary.md)
- event communication contract:
  [docs/event-communication-contract.md](docs/event-communication-contract.md)
- Interface Protocol: [docs/interface-protocol.md](docs/interface-protocol.md)
- feature modules: [docs/modules.md](docs/modules.md)
- memory: [docs/memory.md](docs/memory.md)
- subagent system: [docs/subagent.md](docs/subagent.md)
- dev plan: [docs/dev.md](docs/dev.md)
- smoke-test notes: [docs/smoke-test.md](docs/smoke-test.md)

## License

AIIX is licensed under the [Apache License, Version 2.0](LICENSE).
