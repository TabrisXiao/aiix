# aiix

`aiix` is a prototype backend for an AI agent assistant. The project is backend-first and includes a Textual TUI plus a CLI for local testing and inspection.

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

### Interactive CLI

Start the installed CLI:

```powershell
aiixc
```

Or start the repo-local launcher:

```powershell
python aiix.cli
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

Use `/model` to select `gpt-4.1-mini`, `gpt-5.6-luna`, `gpt-5.6-sol`, or
`claude-sonnet-4-6`. Manage credentials with `/secret`, `/secret.list`,
`/secret.set <item_name> <value>`, and `/secret.clear <item_name>`. Overwrites
and clears use a frontend confirmation continuation. The former `/api` command
is not supported.

Each model selects its provider protocol through `core.models` in `config.json`.
The bundled defaults keep GPT-4.1 mini on Chat Completions and use the Responses
API for GPT-5.6 Luna and Sol:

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
  "gpt-5.6-sol": {
    "adapter_type": "openai_response",
    "credential_name": "openai_api_key"
  }
}
```

Existing workspace files using `"adapter_type": "openai"` remain supported as
a compatibility alias for `openai_chat_completion`.

If you prefer the repo-local launcher, use:

```powershell
python aiix.cli --log
```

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
- `/core.list_tool_call` lists every implemented core tool, and
  `/core.tool_call.<tool_name> ...` executes any of those tools while persisting
  operational history outside the main transcript
- codebase investigation and substantive coding work are delegated to a `coding_engineer` subagent; the major context keeps a compact task-name/agent-ID delegation record plus the critical steps and result while detailed subagent work remains isolated
- tool-call confirmation uses a policy layer; `ShellCommandPolicy` classifies read-only shell commands so they run directly

## More Design Detail

- architecture: [docs/spec.md](C:/Users/Tabris/project/aiix/docs/spec.md)
- event communication contract:
  [docs/event-communication-contract.md](C:/Users/Tabris/project/aiix/docs/event-communication-contract.md)
- Interface Protocol: [docs/interface-protocol.md](C:/Users/Tabris/project/aiix/docs/interface-protocol.md)
- dev plan: [docs/dev.md](C:/Users/Tabris/project/aiix/docs/dev.md)
- subagent system: [docs/subagent.md](C:/Users/Tabris/project/aiix/docs/subagent.md)
- smoke-test notes: [docs/smoke-test.md](C:/Users/Tabris/project/aiix/docs/smoke-test.md)
