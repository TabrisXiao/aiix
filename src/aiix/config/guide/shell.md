# Shell commands and jobs

All shell work runs in one shared shell runtime. Commands run non-interactively
(stdin closed); never start something that waits for keyboard input.

## Foreground vs detached

- `shell_command` (foreground): waits for the command and returns its output. Use
  it for short commands.
- `shell_command` with `mode="job"`: starts a detached job and returns its job
  signature at once. For a main agent the turn then returns to the user, and the
  completion arrives later. An optional `name` labels the job.
- Job tools, keyed by the signature: `shell_job_status`, `shell_job_wait`,
  `shell_job_read` (logs), `shell_job_cancel`.

Detached jobs survive a normal AIIX exit and are reattached on the next start.
Stopping a session cancels its jobs. Job logs live in
`<workspace>/sessions/<session_id>/temp/<signature>/`.

## Settings: core.shell

| Key | Default | Meaning |
| --- | --- | --- |
| `confirm_side_effecting` | `false` | `true`: the user approves every command that may change something; read-only commands still run directly |
| `default_max_runtime_seconds` | `null` | kill jobs after this many seconds (`null`: no limit) |
| `result_tail_bytes` | `32768` | how much output tail a result keeps |
| `cancel_grace_seconds` | `5.0` | wait before force-killing a cancelled job |
| `monitor_interval_seconds`, `heartbeat_interval_seconds`, `stale_after_seconds` | 0.1, 1.0, 10.0 | job supervision timing |

Job concurrency limits are in `capacity`.

## The user's own commands

The user can run a local command directly with `!<command>` in the input line; it
does not go through you.
