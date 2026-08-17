# Durable Shell Execution Design

## Status

Phases 1 through 3 are implemented. Foreground and detached shell calls share the
durable spool in `src/aiix/runtime/shell_execution.py`; the independent process
supervisor lives in `shell_job_runner.py`; every command is wrapped by a child
Job Runtime; and agents can use `shell_job_status`, `shell_job_wait`,
`shell_job_read`, and `shell_job_cancel`.

Still deferred: automatic model wake-up, retention/disk quotas, and stronger
platform-specific supervisor identity verification beyond a fresh heartbeat and
live PID. Those remain design targets below, not current guarantees.

## Problem

The former shell tool started a subprocess in-process and failed after a fixed
30-second wait. The implemented durable execution layer removes that duration
limit and retains this section as the rationale for the replacement.

The desired behavior is:

- check a running command at a regular interval, initially 30 seconds;
- continue waiting while the command and its monitor remain healthy;
- collect output continuously without keeping an unbounded value in memory;
- return useful exit, error, and output information to the agent;
- optionally start the command as a durable job under `.aiix/temp`;
- recover the job state after an AIIX process crash;
- keep cancellation responsive;
- avoid reporting a healthy long-running command as a timeout failure.

## Important Model-Loop Constraint

A model tool call has exactly one result. AIIX cannot return "still running" from
one tool call and later return a second final result for that same call without a
new continuation mechanism.

Intermediate progress therefore has three possible consumers:

1. **The TUI:** stdout/stderr and health events can stream without ending the tool
   call.
2. **A blocked agent run:** the agent waits; the shell tool returns once, when the
   command becomes terminal.
3. **An active agent:** job mode returns a `job_id`; the agent makes a later
   `shell_job_wait`, `shell_job_status`, or `shell_job_read` call.

The recommended first version does not invoke the model every 30 seconds. Doing so
would add token cost and context noise merely to say that a healthy process is
still running. The monitor should keep the original foreground tool call waiting,
while output continues to the UI. Job mode should expose explicit status tools.

## Proposed User-Facing Modes

Keep one `shell_command` tool and add an optional `mode`:

```json
{
  "command": "curl.exe -L -o model.bin https://example/model.bin",
  "working_directory": "C:\\work",
  "mode": "foreground",
  "monitor_interval_seconds": 30,
  "max_runtime_seconds": null
}
```

### Foreground mode

`foreground` remains the default because an interactive tool call should return
its result in the same agent turn.

- Start a durable shell job.
- Wait for a terminal state.
- Every 30 seconds, check the supervisor heartbeat and job manifest.
- If healthy and still running, renew the wait for another 30 seconds.
- Stream new stdout/stderr to the frontend while waiting.
- On completion, return one bounded final `ToolResult` to the agent.
- On cancellation, terminate the command process tree and return an interrupted
  result.
- `max_runtime_seconds: null` means no duration limit. A configured positive
  value is an actual policy timeout, distinct from the monitor interval.

The 30-second interval is a health-check cadence, not a maximum command duration.

### Job mode

```json
{
  "command": "curl.exe -L -o model.bin https://example/model.bin",
  "mode": "job"
}
```

`job` returns immediately after the supervisor has durably accepted the command:

```json
{
  "tool_name": "shell_command",
  "success": true,
  "output": {
    "job_id": "job_01...",
    "status": "running",
    "status_path": ".aiix/temp/jobs/job_01.../job.json"
  }
}
```

The agent can then use:

- `shell_job_status(job_id)` — return a concise current state and only nonempty,
  bounded output details;
- `shell_job_wait(job_id, wait_seconds=30)` — wait for completion or return a
  healthy `running` snapshot when that wait window expires;
- `shell_job_read(job_id, channel, offset, limit)` — read bounded output without
  placing the complete log in model context;
- `shell_job_cancel(job_id)` — request process-tree termination, wait a bounded
  grace period for confirmation, and return a cancellation-specific
  `result`/`output.content` projection.

For the common "start it and answer when done" workflow, the agent should call
`shell_job_wait` after `shell_command(mode="job")`. The wait tool wakes as soon as
the job becomes terminal; it does not need to sleep for the full interval.

## Recommended Architecture

```text
AgentRuntime
  -> RuntimeToolGateway
  -> Orchestrator tool executor
  -> ShellExecutionUnit
       -> ShellJobRepository (.aiix/temp/jobs)
       -> ShellJobSupervisor process
            -> command process tree
            -> stdout.log / stderr.log
            -> atomic job.json + result.json
       -> monitor / waiters / cancellation
  -> normalized ToolResult
  -> persisted tool message
  -> next model iteration
```

### `ShellExecutionUnit`

Add a backend unit, owned and started by application composition, responsible for:

- validating shell requests;
- creating job directories and initial manifests;
- launching supervisors;
- monitoring heartbeat and terminal state;
- maintaining in-process wait conditions for low-latency completion;
- reading bounded log ranges;
- cancelling process trees;
- reconciling job records on startup;
- applying retention and cleanup policy.

The existing `execute_shell_tool` becomes a thin adapter over this unit. Tool
handlers should not directly own `Popen`, reader threads, or recovery logic.

### Why use a supervisor process

Persisting only a PID is insufficient:

- AIIX cannot reliably obtain an exit code from a process that is no longer its
  child after restart.
- A PID can be reused.
- Pipes connected to a dead AIIX process cannot be reattached safely.
- Killing only `shell=True`'s shell process may leave descendants alive.

Instead, launch a small AIIX-owned supervisor process. The supervisor:

1. opens `stdout.log` and `stderr.log` itself;
2. launches the command in a distinct process group;
3. updates a heartbeat in `job.json` atomically;
4. waits for the command and records its exit code;
5. writes `result.json` atomically before entering a terminal state;
6. handles a durable cancellation request and terminates the process tree.

Because logs go directly to files, a command can continue through a TUI/backend
crash. A restarted AIIX can read the manifest without reattaching pipes. If the
supervisor itself dies, heartbeat expiry lets AIIX classify the job as `lost`
rather than claiming an ordinary command failure.

This design requires platform-specific process-tree handling:

- Windows: create a new process group and use an appropriate tree termination
  mechanism. Store the supervisor creation time and executable identity in
  addition to its PID to guard against PID reuse.
- POSIX: create a new session/process group and signal the group on cancellation.

## Durable Layout

Use the integrated workspace temp directory:

```text
<AIIX_HOME>/temp/jobs/<job_id>/
  job.json
  result.json          # present only after a terminal result is committed
  stdout.log
  stderr.log
  cancel.request       # optional durable cancellation marker
```

Do not place job state in the repository-local `data/` directory.

### `job.json`

```json
{
  "schema_version": 1,
  "job_id": "job_01...",
  "session_id": "sess_...",
  "source_runtime_id": "runtime_agent_...",
  "turn_signature": "sig_turn_...",
  "signature": "sig_tool_...",
  "command": "curl.exe ...",
  "working_directory": "C:\\work",
  "status": "running",
  "requested_at": "...",
  "started_at": "...",
  "updated_at": "...",
  "heartbeat_at": "...",
  "finished_at": null,
  "supervisor_pid": 1234,
  "supervisor_started_at": "...",
  "command_pid": 5678,
  "return_code": null,
  "stdout_bytes": 1000,
  "stderr_bytes": 0,
  "error": null
}
```

Allowed states:

```text
queued -> starting -> running -> succeeded
                             -> failed
                             -> cancelling -> cancelled
                             -> lost
```

Every state transition uses write-to-temporary-file plus atomic replace. Readers
must never observe a partially written JSON file.

### `result.json`

```json
{
  "job_id": "job_01...",
  "status": "failed",
  "return_code": 7,
  "started_at": "...",
  "finished_at": "...",
  "duration_seconds": 92.4,
  "stdout_bytes": 1200,
  "stderr_bytes": 340,
  "error": "Command exited with code 7.",
  "stdout_tail": "...",
  "stderr_tail": "...",
  "stdout_truncated": true,
  "stderr_truncated": false
}
```

The full output stays in the log files. The manifest and `result.json` are
internal recovery/debug records and are not copied wholesale into model context.
Agent-facing status and wait results contain `job_id`, `status`, and `updated_at`,
plus only nonempty bounded output or a concise error. Null/default fields,
internal `runtime_id`, process return codes, byte counts, and `finished_at` are
omitted. An explicit `shell_job_read` call provides paged raw output when needed.

Cancellation has its own operation-specific projection. `result` is `success` or
`failed`; `output` contains only `job_id` and `content`. Content is `terminated`
only after terminal cancellation is observed, `terminated_already` when the job
was previously cancelled, `finished_already` when another terminal outcome
already existed, or the concise reason when `result` is `failed`. It never
returns a stale generic `running` snapshot as a successful cancel result.

## Monitor Algorithm

The foreground monitor should use a condition/event for immediate wake-up and a
30-second maximum wait interval:

```text
loop:
  read current manifest
  emit newly appended stdout/stderr chunks to the frontend

  if status is terminal:
    return normalized final result

  if cancellation requested:
    request supervisor cancellation
    continue until cancelled/lost or cancellation grace expires

  if heartbeat is stale:
    verify supervisor identity
    if supervisor is gone:
      atomically mark job lost
      return failure with last output tails

  if max_runtime_seconds is configured and exceeded:
    request cancellation with reason policy_timeout
    continue until terminal

  wait until notified or 30 seconds pass
```

A normal interval expiry is not an error. It only causes another health check.

Heartbeat should be more frequent than the monitor cadence, for example every
five seconds. A job should be considered stale only after multiple missed
heartbeats, not after one slow filesystem write.

## Returning Progress to the Agent

### Recommended behavior

- Foreground mode: do not call the model for periodic progress. Stream output to
  the TUI and keep the tool call open until terminal.
- Job mode: return `job_id` immediately. Let the model explicitly call status,
  read, or wait tools.
- `shell_job_wait` may return a nonterminal snapshot after its requested wait
  window, allowing the agent to inspect progress or do other work.

Example nonterminal wait result:

```json
{
  "tool_name": "shell_job_wait",
  "success": true,
  "output": {
    "job_id": "job_01...",
    "status": "running",
    "elapsed_seconds": 60.1,
    "stdout_tail": "Downloading: 42%",
    "stderr_tail": "",
    "next_stdout_offset": 9182
  }
}
```

Here `success: true` means the status request succeeded, not that the command has
finished. Consumers must inspect `output.status`.

### Deferred automatic agent wake-up

Do not implement unsolicited model wake-up in the first version. Automatically
starting an agent turn when a background job completes introduces:

- a durable continuation queue;
- exactly-once delivery requirements;
- conflicts with the one-active-run-per-session invariant;
- ordering rules when the user starts another run first;
- provider continuation recovery, especially for stateless Responses calls;
- user-visible cost from a model call they did not just submit.

A future `notify_agent: true` option can enqueue a durable internal message, but
it should be a separate design. Explicit `shell_job_wait` provides the requested
"return when the job responds" behavior without creating a hidden run.

## Failure Semantics

Return precise, normalized errors:

| Condition | Job state | Agent-visible error |
| --- | --- | --- |
| process cannot start | `failed` | original OS/Python launch error |
| exit code is zero | `succeeded` | `null` |
| exit code is nonzero | `failed` | `Command exited with code N.` plus stderr tail |
| configured runtime limit exceeded | `cancelled` | `Shell command exceeded max_runtime_seconds.` |
| user/run cancellation | `cancelled` | `Shell command interrupted.` |
| supervisor heartbeat lost and process absent | `lost` | `Shell supervisor stopped unexpectedly.` |
| manifest or result is corrupt | `lost` | validation error plus preserved log paths |
| AIIX restarts while supervisor is healthy | unchanged | monitoring resumes |
| AIIX restarts after command completed | terminal manifest | final result is reconstructed |

Never use `Unknown tool failure.` when a return code, timeout, cancellation reason,
supervisor state, or stderr tail can explain the failure.

## Persistence and Agent Context

Before launching the supervisor, persist the pending agent tool call and its
`job_id`. Today the assistant tool-call message and tool result are saved together
only after execution. The new order should be:

1. persist assistant tool-call message with durable job metadata;
2. launch/accept the job;
3. persist job state independently under `temp/jobs`;
4. on terminal state, persist the tool-result message;
5. continue the model loop.

If AIIX crashes between steps 2 and 4, startup reconciliation can locate the job.
For foreground calls, completing the original model continuation after a restart
requires additional durable runtime continuation state. The first implementation
should therefore recover the job and expose its result, but mark the original run
`interrupted`; the user or agent can inspect the recovered job on the next turn.

Trying to silently resume the exact model turn is unsafe until AIIX also persists
provider-specific Responses continuation items and defines exactly-once model-call
semantics.

## Startup Reconciliation

On `ShellExecutionUnit.start()`:

1. scan only `<AIIX_HOME>/temp/jobs/*/job.json`;
2. validate schema and ensure every resolved path stays under the jobs root;
3. leave terminal jobs unchanged;
4. for nonterminal jobs, verify heartbeat and supervisor identity;
5. if healthy, register the job with the in-process monitor;
6. if `result.json` exists, reconcile the manifest to its terminal state;
7. if the supervisor is gone with no final result, mark the job `lost` and retain
   logs for diagnosis;
8. mark a stale owning run `interrupted`; do not fabricate an assistant response.

Direct `/core.tool_call.shell_command` and agent-originated shell calls should use
the same job repository and reconciliation logic. They may have different owning
records, but should not have two process management implementations.

## Cancellation and Shutdown

- `/stop` cancels the owning foreground job through the existing run token.
- `shell_job_cancel` cancels a detached job explicitly.
- Graceful AIIX shutdown requests cancellation for foreground jobs and waits a
  bounded grace period.
- Detached `job` mode should survive ordinary frontend/backend shutdown unless the
  user explicitly cancels it.
- Hard process termination is handled by supervisor persistence and reconciliation.
- Cancellation targets the entire command process tree, not only the `shell=True`
  wrapper process.

The manifest must record whether the job is foreground or detached so shutdown
can apply the correct policy.

## Output Handling

- Supervisor writes bytes directly to `stdout.log` and `stderr.log`.
- A monitor tails logs from stored byte offsets and emits existing stream chunks.
- Decode for display with an explicit configurable encoding and replacement for
  invalid byte sequences; retain original bytes on disk.
- Cap output included in `ToolResult` independently for stdout and stderr.
- Include file paths, byte counts, offsets, and truncation flags in the result.
- Avoid reading entire log files merely to calculate a tail.
- TUI suppression policy continues to decide whether raw chunks are shown.
- Job progress UI remains keyed by tool `signature` or `job_id`, so concurrent jobs
  update their own lines.

## Configuration

Suggested backend defaults:

```json
{
  "shell": {
    "monitor_interval_seconds": 30,
    "heartbeat_interval_seconds": 5,
    "stale_after_seconds": 20,
    "cancel_grace_seconds": 5,
    "default_max_runtime_seconds": null,
    "result_tail_bytes": 32768,
    "job_retention_hours": 72,
    "max_retained_job_bytes": 1073741824
  }
}
```

Validate minimum and maximum values. Session overrides may reduce limits but
should not silently expand an administrator-defined ceiling.

## Security and Safety

- Keep the existing shell confirmation policy in front of both modes.
- Treat `job_id` as an opaque validated identifier, never a path supplied by the
  model.
- Resolve every job path and ensure it remains inside the configured jobs root.
- Do not expose arbitrary log-file paths through read tools.
- Consider that commands and output may contain secrets. Restrict file permissions
  to the current user and define redaction separately from process supervision.
- Cleanup must operate only on validated job directories below the exact jobs root.
- Do not delete running or unreconciled jobs.
- Limit disk consumption and surface a clear failure if output storage is full.

## Integration Points

Expected code areas for implementation:

- `src/aiix/runtime/shell_execution.py` — unit, repository interface, monitoring;
- `src/aiix/runtime/shell_job_runner.py` — supervisor process entry point;
- `src/aiix/runtime/shell_tool.py` — thin tool definitions and adapters;
- `src/aiix/runtime/tool_registry.py` — optional job-aware result structures only
  if `ToolResult` cannot carry the required metadata cleanly;
- `src/aiix/bootstrap.py` — construct/start/stop the execution unit;
- `src/aiix/orchestration/orchestrator.py` — cancellation ownership and recovered
  run handling;
- `src/aiix/orchestration/session_service.py` — durable pending agent tool-call
  metadata and reconciliation;
- `src/aiix/orchestration/event_contract.py` — only if a distinct typed job-status
  event is needed; ordinary output can continue using stream chunks;
- `src/aiix_tui/app.py` — render job state keyed by `job_id`/tool `signature`;
- `docs/spec.md` and `docs/event-communication-contract.md` — update contracts
  when implementation begins.

The storage service should not depend on filesystem-specific details. If job
records later become permanent session history, introduce a repository interface.
The `.aiix/temp` job spool is execution infrastructure and may initially remain a
filesystem adapter owned by `ShellExecutionUnit`.

## Implementation Phases

### Phase 1: renewable foreground monitor (implemented)

- Replace the fixed 30-second timeout with a loop.
- Preserve partial stdout/stderr on every failure path.
- Derive a useful error for nonzero exit codes.
- Keep current stream and cancellation behavior.
- Add configurable `max_runtime_seconds`.

This fixes long commands but does not survive a hard AIIX crash.

### Phase 2: durable job spool and supervisor (implemented)

- Add job directory schema and atomic manifests.
- Redirect output to log files.
- Add supervisor heartbeat and process-tree cancellation.
- Make foreground execution use the job subsystem internally.
- Reconcile jobs on startup.

### Phase 3: agent-visible job mode (implemented)

- Add `mode: job`.
- Add status, wait, read, and cancel tools.
- Add bounded output and pagination tests.
- Preserve one active model run per session while allowing detached jobs.

### Phase 4: durable safe-checkpoint notification (implemented)

- Persist one pending completion notice in each accepted detached-job manifest.
- Insert a deterministic backend context message before acknowledging delivery,
  so a crash between writes cannot duplicate it.
- Incorporate notices at the owning agent's next safe checkpoint; do not start an
  unsolicited paid model turn or attempt unsafe provider continuation replay.
- Route jobs created by one-shot subagents to the session-lifetime main agent.

## Verification Plan

Tests should use short intervals and fake clocks where possible; no test should
actually wait 30 seconds.

Required cases:

- command runs across several monitor intervals and succeeds;
- command runs across several intervals and exits nonzero;
- launch error preserves exact error;
- stdout/stderr stream while the command runs;
- partial output is retained on timeout, cancellation, and supervisor loss;
- cancellation kills descendants, not just the shell wrapper;
- two jobs complete out of order without cross-correlating output;
- output tail truncation and offset reads are correct;
- AIIX restart while supervisor is running reattaches monitoring;
- AIIX restart after supervisor completion reconstructs the result;
- dead supervisor becomes `lost` after heartbeat expiry;
- corrupt manifests do not escape the jobs root or crash startup;
- disk-full and permission errors become explicit failures;
- retention never removes live jobs;
- foreground jobs cancel on `/stop`;
- detached jobs survive normal frontend shutdown;
- recovered runs are marked interrupted without fabricating model output;
- no live provider API calls are required by the regression suite.

## Current Operational Guidance

One durable execution engine now powers both foreground and detached operation;
there is no second in-memory process-management path.

For the initial agent behavior:

- use foreground mode when the agent must wait for the result;
- use job mode when work should continue independently;
- use `shell_job_wait` when the agent should resume as soon as that job completes;
- keep periodic progress in the TUI unless the agent explicitly asks for a status
  snapshot.
