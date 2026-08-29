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
- canonical secret configuration loading

The frontend confirmation UI is exercised separately:

```powershell
python scripts/test_cli_prompt.py
```

It drives a real `PromptSession`, approves a secret overwrite through the CLI's
numbered interaction, and verifies that the value never reaches the renderer
contract.

The TUI wrapper has a headless integration check:

```powershell
python scripts/test_tui_interface.py
```

It checks shared commands, local terminal execution, the default-no confirmation
modal, mock conversation rendering, and clean in-process shutdown.

Durable shell-job lifecycle and restart recovery are exercised separately:

```powershell
python scripts/test_shell_jobs.py
```

This starts a detached command, verifies persisted/paged output, shuts AIIX down
without killing the command, reattaches it from a fresh application context, and
checks explicit cancellation plus `max_runtime_seconds`.

Frontend runtime controls and opt-in lifecycle projection are covered by:

```powershell
python scripts/test_runtime_frontend.py
```

It checks first-reply correlation, runtime list/status serialization,
cross-session rejection, CLI rendering, lifecycle watching, and emergency job
cancellation. `test_cli_interrupt.py` also verifies a generic Agent Runtime
instruction closes as `rejected` when its run is interrupted.

Scheduler saturation and bounded mailboxes are covered by:

```powershell
python scripts/test_runtime_scheduler.py
```

It checks runtime, child, operation, and provider limits; bounded waiting and
lease release; explicit admission errors; and instruction/request mailbox
overflow without creating rejected workers, records, or artifacts.

Terminal lifecycle retention and artifact quotas are covered by:

```powershell
python scripts/test_runtime_retention.py
```

It verifies age/count record pruning, operation/job byte quotas, active and
corrupt-artifact protection, quota-shortfall reporting, conditional terminal
deletion, and destructive path containment.

Backend confirmation and recovery milestones are covered by:

```powershell
python scripts/test_tool_confirmation.py
python scripts/test_runtime_recovery_metadata.py
```

These verify approve/reject/stale/cancel behavior through the real event
contract and restart reconciliation of active turns and paused confirmations.

## Interactive CLI

Start the installed CLI:

```powershell
$env:AIIX_MODEL_BACKEND="mock"
aiixc
```

Useful commands:

```text
/help
/secret
/secret.list
/secret.set claude_api_key example-value
/secret.clear claude_api_key
/model
/runtime.list
/runtime.watch all
/tool.confirm <signature> <approve|reject>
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
