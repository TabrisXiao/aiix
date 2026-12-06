# aiix

`aiix` is a local AI agent assistant. One in-process backend owns sessions, model inference, tools, and recovery; the Textual TUI (`aiix`) and the plain CLI (`aiixc`) are thin frontends over it.

## Requirements

- Python `3.11+`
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

Memory is shared by every session and lives in `<workspace>/memory.json` by
default. Load a different memory file, or the `memory.json` inside a folder, with
`--load_memory` (both `aiix` and `aiixc` accept it):

```powershell
aiix --load_memory .\memories\work.json
```

The file is portable and minimal. It holds five classes of memory, each a
fixed-size most-recent-first queue: `conversation`, `experience`, `key_info`,
`terms`, and `behavior`. Each class can be turned off or resized under
`core.memory` in `config.json`, and `enable_memory: false` in `core.agent` turns
memory off for a session. Only one session at a time may write to a memory file;
others read it. See `docs/memory.md` for the design and its implementation status.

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
- the major agent can call `shell_command` and `call_subagent`
- `shell_command` uses a durable child Job Runtime. Its default `foreground`
  mode waits and streams as before; `{"command": "...", "mode": "job"}`
  returns immediately with a runtime/job ID
- detached jobs persist logs and manifests under `$AIIX_HOME/temp/jobs` and can
  be inspected with `shell_job_status`, `shell_job_wait`, `shell_job_read`, or
  cancelled with `shell_job_cancel`; healthy jobs reattach after AIIX restarts,
  and completion is incorporated once at the owning agent's next safe checkpoint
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

- architecture: [docs/spec.md](C:/Users/Tabris/project/aiix/docs/spec.md)
- event communication contract:
  [docs/event-communication-contract.md](C:/Users/Tabris/project/aiix/docs/event-communication-contract.md)
- Interface Protocol: [docs/interface-protocol.md](C:/Users/Tabris/project/aiix/docs/interface-protocol.md)
- dev plan: [docs/dev.md](C:/Users/Tabris/project/aiix/docs/dev.md)
- subagent system: [docs/subagent.md](C:/Users/Tabris/project/aiix/docs/subagent.md)
- smoke-test notes: [docs/smoke-test.md](C:/Users/Tabris/project/aiix/docs/smoke-test.md)

## License

AIIX is licensed under the [Apache License, Version 2.0](LICENSE).
