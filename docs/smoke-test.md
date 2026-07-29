# aiix Smoke Tests

## Purpose

These scripts exercise the current in-process orchestration and shared Interface
Protocol without making a live provider request.

## Interface Protocol

Run:

```powershell
python scripts/test_interface_input.py
```

This verifies:

- plain text becomes a typed `RUN_MESSAGE` event
- `/`, dotted `/parent.subcommand`, `!`, and escape parsing
- shared command registration
- `/secret`, `/secret.list`, `/secret.set`, and `/secret.clear`
- confirmation continuation approval and rejection
- secret values do not enter `InterfaceResponse`
- canonical and legacy secret configuration loading

The frontend confirmation UI is exercised separately:

```powershell
python scripts/test_cli_prompt.py
```

It drives a real `PromptSession`, approves a secret overwrite through the CLI
`[y/N]` prompt, and verifies that the value never reaches the renderer contract.

The TUI wrapper has a headless integration check:

```powershell
python scripts/test_tui_interface.py
```

It checks shared commands, local terminal execution, the default-no confirmation
modal, mock conversation rendering, and clean in-process shutdown.

## Interactive CLI

Start the repository-local CLI:

```powershell
$env:AIIX_MODEL_BACKEND="mock"
python aiix.cli
```

Useful commands:

```text
/help
/secret
/secret.list
/secret.set claude_api_key example-value
/secret.clear claude_api_key
/model
/q
```

Use `--log` for formatted traces or `--log raw` for structured responses and
typed-event serialization.

## Full Regression Pass

From PowerShell:

```powershell
$tests = Get-ChildItem scripts -Filter "test_*.py"
foreach ($test in $tests) {
  python $test.FullName
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
python scripts/smoke_concurrency.py
```

Individual provider translation tests use fakes and require no API keys.
