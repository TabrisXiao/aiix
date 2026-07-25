# aiix

`aiix` is a prototype backend for an AI agent assistant. The project is backend-first, uses `stdio` as the current transport, and includes a CLI for local testing and inspection.

## Requirements

- Python `3.11+`
- optional: an OpenAI API key for real model calls

## Install

From the repo root:

```powershell
python -m pip install -e .
```

After install, you can start the CLI with:

```powershell
aiix-cli
```

If you do not want to install the package yet, the local launcher also works:

```powershell
python aiix.cli
```

## Main Ways To Run

### Interactive CLI

Start the installed CLI:

```powershell
aiix-cli
```

Or start the repo-local launcher:

```powershell
python aiix.cli
```

Use formatted protocol logs:

```powershell
aiix-cli --log
```

Use raw protocol logs:

```powershell
aiix-cli --log raw
```

Override the API key for the current session:

```powershell
aiix-cli --api_key=YOUR_API_KEY
```

If you prefer the repo-local launcher, use:

```powershell
python aiix.cli --log
```

### Backend Only

Run the backend directly in `stdio` mode:

```powershell
python -m aiix.main --mode stdio
```

## Mock Backend Mode

For local testing without a live OpenAI call, enable the mock backend.

Set `AIIX_MODEL_BACKEND=mock` in your shell, then run:

```powershell
aiix-cli --log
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

### Subagent Context Test

Drives one delegated investigation against the mock backend and prints what the
major agent's model context looks like versus the subagent's, then asserts the
subagent's search/read churn never leaks into the major context:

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

- transport is currently framed `stdio`
- filesystem storage is the current default
- secrets are kept in memory only
- new sessions include a backend-generated runtime environment heads-up message for the model
- the major agent can call `shell_command` and `delegate_to_subagent`
- multi-step investigation is delegated to a `codebase_explorer` subagent that works in an isolated context and returns only a compact summary, keeping the major context tight
- tool-call confirmation uses a policy layer; `ShellCommandPolicy` classifies read-only shell commands so they run directly

## More Design Detail

- architecture: [docs/spec.md](C:/Users/Tabris/project/aiix/docs/spec.md)
- dev plan: [docs/dev.md](C:/Users/Tabris/project/aiix/docs/dev.md)
- subagent system: [docs/subagent.md](C:/Users/Tabris/project/aiix/docs/subagent.md)
- smoke-test notes: [docs/smoke-test.md](C:/Users/Tabris/project/aiix/docs/smoke-test.md)
