# Shell commands and jobs

The main agent delegates commands to an `operator` or `coder` via
`start_subagent`. It can manage existing jobs. Direct user commands remain
available. See `delegation`.

All shell work runs in one shared shell runtime. Commands run non-interactively
(stdin closed); never start something that waits for keyboard input.

## Foreground vs detached

- `shell_command` (foreground): waits for the command and returns its output. Use
  it for short commands.
- `shell_command` with `mode="job"`: starts a detached job and returns its job
  signature at once. The child owns the job until it hands it off using
  `yield_control`. An optional `name` labels the job.
- Job tools, keyed by the signature: `shell_job_status`, `shell_job_wait`,
  `shell_job_read` (logs), `shell_job_cancel`.

## Jobs from an earlier AIIX run

Detached jobs keep running after AIIX exits. When AIIX starts and finds jobs an
earlier run left unfinished, it asks the user once whether to recover them:

- recover: running jobs are reattached; jobs that ended while AIIX was closed take
  their result; jobs whose supervisor died are marked `lost`;
- deny: the jobs are stopped and their files deleted.

Closing without an answer leaves them for the next start; `/jobs.recover` asks again.
A job's completion notice reaches you only when its session is open in AIIX; for
another session it waits until the user opens that session, and is dropped after
`notice_expiry_days`. Stopping a session cancels its jobs. Job logs live in
`<workspace>/sessions/<session_id>/temp/<signature>/`.

## Settings: core.shell

| Key | Default | Meaning |
| --- | --- | --- |
| `confirm_side_effecting` | `false` | `true`: the user approves every command that may change something; read-only commands still run directly |
| `default_max_runtime_seconds` | `null` | kill jobs after this many seconds (`null`: no limit) |
| `result_tail_bytes` | `32768` | how much output tail a result keeps |
| `notice_expiry_days` | `10` | drop a completion notice still waiting for its session after this many days |
| `cancel_grace_seconds` | `5.0` | wait before force-killing a cancelled job |
| `monitor_interval_seconds`, `heartbeat_interval_seconds`, `stale_after_seconds` | 0.1, 1.0, 10.0 | job supervision timing |

Job concurrency limits are in `capacity`.

## The user's own commands

The user can run a local command directly with `!<command>` in the input line; it
does not go through you.
