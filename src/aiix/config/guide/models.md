# Models and credentials

## Choosing a model

- `/model` lists configured models; the user then enters a number to pick one.
- `/model <name or number>` picks one directly. It switches the current session and
  saves it as `core.agent.model`, the default for new sessions.
- Subagents inherit the parent's model and credentials.

## The catalog: core.models

Each entry maps a model name to its adapter and credential:

```json
{"core": {"models": {
  "claude-sonnet-5-5": {
    "adapter_type": "anthropic",
    "credential_name": "claude_api_key",
    "context_window": 1000000
  }
}}}
```

- `adapter_type` is exactly one of `openai_chat_completion`, `openai_response`,
  `anthropic`. Any other value is rejected.
- `credential_name` names an entry in the `secrets` section.
- `context_window` (tokens, optional) sizes the `ctx` display and determines
  the ratio-based compaction limit when `core.context.limit_tokens` is unset.

To add a model: add an entry under `core.models` (see `configuration` for how to
edit), restart, then `/model <name>`. The name is sent to the provider as is, so it
must be the provider's real model id.

## API keys

Secret names configured by default: `openai_api_key`, `claude_api_key`,
`brave_search_api_key` (web search), and `openai_admin_api_key` /
`claude_admin_api_key` (only for `/cost.today`).

- `/secret.list` shows each name and whether it has a value.
- `/secret.set <name> <value>` stores one, in the OS vault (Windows Credential
  Manager, macOS Keychain) when its `use_credential_store` is true.
- `/secret.clear <name>` removes one, after confirmation.
- Environment variables also work: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
  `BRAVE_SEARCH_API_KEY`.
- `aiix --api_key <key>` / `aiixc --api_key <key>` overrides the selected model's
  key for one launch.

The user types secrets. Never ask for a key in chat, echo one, or put one in a
file. A new secret name is a new entry under `secrets`:
`{"type": "PAT", "use_credential_store": true}`.

## Offline mode

`AIIX_MODEL_BACKEND=mock` replaces every provider with a deterministic mock. No key
is needed; useful for trying AIIX or running tests.
