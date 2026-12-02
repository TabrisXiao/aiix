# Capacity and retention (core.runtime)

Concurrency limits:

| Key | Default |
| --- | --- |
| `max_active_runtimes` / `max_active_runtimes_per_session` | 256 / 32 |
| `max_child_runtimes_per_parent` (parallel subagents per agent) | 8 |
| `max_active_operations` / `max_active_operations_per_session` | 64 / 16 |
| `max_shell_execution_operations_per_session` | 8 |
| `max_tool_operations` | 4 |
| `max_provider_operations` (parallel model calls) | 8 |
| `max_active_shell_jobs` / `max_active_shell_jobs_per_session` | 64 / 8 |
| `max_waiters`, `max_instructions_per_runtime`, `max_requests_per_runtime` | 64, 32, 64 |
| `admission_timeout_seconds` (wait for a free slot; 0 refuses at once) | 0.0 |

Internet limits are in `core.internet` (see `internet`).

Retention, `core.runtime.retention`: `cleanup_interval_seconds` (300),
`initial_delay_seconds` (60; the first pass after AIIX starts),
`terminal_record_max_age_days` (90), `terminal_records_per_session` (1000),
`terminal_records_global` (10000), `operation_artifact_max_age_days` (14),
`operation_artifact_max_bytes` (512 MiB), `job_artifact_max_age_days` (30),
`job_artifact_max_bytes` (2 GiB), `internet_artifact_max_age_days` (14),
`internet_artifact_max_bytes` (1 GiB), `temp_prompt_max_bytes` (4 GiB).

Only finished records and inactive artifacts are deleted. Every change here needs a
restart.
