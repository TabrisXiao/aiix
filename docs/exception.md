# AIIX Exception And Special-Case Register

This document records behavior that is correct or unavoidable but surprising,
platform-specific, provider-specific, or easy for an agent or maintainer to
misdiagnose. It is a durable record for exceptions and unusual implementation
notes across the whole project, not only shell execution.

Use `docs/dev.md` for unfinished work and ordinary bugs. Use this register when a
future session would benefit from knowing that an observed symptom has a
non-obvious cause, constraint, or required workaround.

## How To Maintain This Register

- Give every entry a stable `EXC-NNN` identifier.
- Record the visible symptom before explaining the cause.
- Distinguish intentional behavior from a defect or provider limitation.
- Link to the implementation, configuration, and regression check when they
  exist.
- Use `Active`, `Mitigated`, or `Obsolete` as the status. Do not delete an old
  record merely because the behavior was fixed; mark it obsolete and describe
  what replaced it.
- Keep entries concise. Detailed architecture still belongs in the closest
  subject document such as `spec.md`, `subagent.md`, or
  `event-communication-contract.md`.
- Never copy credentials, user prompts, private session content, or complete
  debug bundles into this file.

## Index

| ID | Area | Status | Summary |
| --- | --- | --- | --- |
| `EXC-001` | Windows shell | Mitigated | `timeout.exe` rejects AIIX's noninteractive stdin with a misleading redirection error. |
| `EXC-002` | Windows `cmd.exe` | Active | One-line and multiline `for` loops have different grouping, expansion, and percent-sign rules. |
| `EXC-003` | OpenAI gateways | Active | Models that combine reasoning and tools may require the Responses adapter. |

## EXC-001: Windows `timeout.exe` And Noninteractive Stdin

**Status:** Mitigated  
**Applies to:** Windows `shell_command`, in foreground and detached-job modes

### Symptom

A command containing Windows `timeout.exe` fails immediately with exit code 1
and stderr similar to:

```text
ERROR: Input redirection is not supported, exiting the process immediately.
```

This can happen even when the only visible redirection in the command is stdout
redirection such as `> nul`. An agent may consequently claim that output
redirection is unsupported.

### Cause

AIIX deliberately starts shell jobs with `stdin=subprocess.DEVNULL`. Shell tools
are supervised, noninteractive operations; they must not consume keystrokes from
the CLI or TUI, wait forever on an invisible prompt, or keep a detached job tied
to its originating terminal.

Windows `timeout.exe` expects a real console input handle. It describes a missing
or redirected console stdin as "Input redirection," even though `> nul` redirects
stdout and is unrelated to the failure. Giving the process an ordinary stdin pipe
would still not satisfy `timeout.exe`; it requires console input.

### Expected Behavior And Guidance

- Keep shell stdin disabled by default.
- Do not infer that `>`, `>>`, `2>`, or normal pipeline output handling is
  unsupported from this message.
- Use PowerShell `Start-Sleep` for a noninteractive delay:

  ```powershell
  powershell -NoProfile -Command "Start-Sleep -Seconds 10"
  ```

- A future interactive shell mode would require explicit terminal ownership and
  input routing, preferably through ConPTY. It must not be implemented by simply
  letting every shell command inherit the frontend's stdin.

### Current Mitigation

The `shell_command` tool description tells the model that stdin is disabled and
recommends `Start-Sleep`. The result boundary also recognizes this exact Windows
failure. It preserves raw stderr for debugging while adding a model-facing
diagnostic that explains that disabled stdin—not stdout redirection—caused the
failure. The same diagnostic is included in foreground results, job-status
snapshots, and detached-job completion notifications.

### References

- Agent-facing tool definition: `src/aiix/runtime/shell_tool.py`
- Process stdin policy: `src/aiix/runtime/shell_job_runner.py`
- Result diagnostic: `src/aiix/runtime/shell_execution.py`
- Regression coverage: `scripts/test_shell_jobs.py`

## EXC-002: Windows `cmd.exe` Loop Parsing And Expansion

**Status:** Active  
**Applies to:** Windows commands sent through `shell_command`

### Symptom

This command appears to request six delayed timestamps but prints six identical
timestamps immediately and then fails or delays only once:

```cmd
for /L %i in (1,1,6) do @echo %time% & timeout /t 10 > nul
```

### Cause

There are three independent `cmd.exe` rules involved:

1. `&` separates commands. Without a parenthesized loop body, only
   `@echo %time%` belongs to `for`; `timeout` runs after the loop.
2. Percent variables such as `%time%` in a parenthesized block may be expanded
   when the block is parsed, producing the same value on every iteration. Delayed
   expansion uses `!time!` and requires delayed expansion to be enabled.
3. A one-line command evaluated directly by `cmd.exe` uses `%i`, while a batch
   file uses `%%i`. AIIX writes multiline Windows shell input to a temporary
   `.cmd` file, so multiline loop variables require the batch-file form.

### Guidance

Prefer PowerShell for timed Windows loops because its grouping and variable
evaluation are unambiguous:

```powershell
powershell -NoProfile -Command "for ($i = 0; $i -lt 6; $i++) { Get-Date -Format T; Start-Sleep -Seconds 10 }"
```

When `cmd.exe` is required, deliberately choose the correct one-line or `.cmd`
syntax, group the entire loop body, and account for variable expansion. Do not
attribute these parsing rules to AIIX's redirection or scheduling layers.

### References

- Multiline command handling: `src/aiix/runtime/shell_job_runner.py`
- Tool syntax guidance: `src/aiix/runtime/shell_tool.py`
- Multiline loop regression: `scripts/test_shell_jobs.py`

## EXC-003: OpenAI Reasoning, Tools, And Adapter Selection

**Status:** Active  
**Applies to:** OpenAI models configured with tool definitions and reasoning

### Symptom

A model request through `/v1/chat/completions` can fail with an HTTP 400 error
similar to:

```text
Function tools with reasoning_effort are not supported for this model in
/v1/chat/completions. Use /v1/responses or set reasoning_effort to 'none'.
```

An older or manually edited workspace may also use the legacy adapter name
`openai`, which is not a supported adapter type.

### Cause

Adapter choice is a provider transport concern, not an agent-runtime concern.
The Chat Completions and Responses endpoints have different capabilities and
payload shapes. A model that supports reasoning does not necessarily support the
same reasoning-and-tool combination through Chat Completions.

### Expected Behavior And Guidance

- Use `openai_response` for models whose reasoning-and-tool combination requires
  `/v1/responses`.
- Use `openai_chat_completion` only for models intentionally routed through
  `/v1/chat/completions`.
- Do not use the removed legacy value `openai`.
- Current bundled configuration routes `gpt-5.6-luna`, `gpt-5.6-sol`,
  `gpt-6.1-sol`, `gpt-6-sol`, and `gpt-6-luna` through `openai_response`. The
  GPT-6 family needs the Responses API for tool calling.
- Keep provider-specific translation and compatibility handling inside model
  gateways. Do not add model-specific branches to the agent loop.

### References

- Bundled model routing: `src/aiix/config/default_config.json`
- Gateway implementations and compatibility handling:
  `src/aiix/runtime/model_gateway.py`
- Composition and adapter map: `src/aiix/bootstrap.py`
- Regression coverage: `scripts/test_openai_gateways.py` and
  `scripts/test_model_selection.py`

## Entry Template

Copy this section when adding a new record:

```markdown
## EXC-NNN: Short Descriptive Title

**Status:** Active | Mitigated | Obsolete  
**Applies to:** Platform, provider, module, or execution mode

### Symptom

Describe exactly what a user, agent, log, or test observes.

### Cause

Explain the non-obvious technical reason and whether it is intentional.

### Expected Behavior And Guidance

State what callers and maintainers should do, and what they should not infer.

### Current Mitigation

Describe any guard, normalization, fallback, or compatibility behavior.

### References

- Implementation: `path/to/file.py`
- Configuration or contract: `path/to/file.json`
- Regression coverage: `scripts/test_relevant_behavior.py`
```
