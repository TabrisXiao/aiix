# Delegation and working areas

Delegate every shell command, engineering task, review and web search with `start_subagent`
(area, task_name, task). It returns at once; the subagent's compact completion
(critical steps, result, references, confidence) arrives later as a new input.
Give a self-contained task: goal, constraints, desired outcome, how to verify.

## Subagent areas

| Area | Tools | Use for |
| --- | --- | --- |
| `coder` | shell, jobs, `apply_patch`, `yield_control` | implementation, debugging and tests |
| `operator` | shell, jobs, `yield_control` | running local commands |
| `code_reviewer` | inspection commands, jobs, `yield_control` | finding defects and regressions |
| `explorer` | inspection commands, jobs, `yield_control` | locating and explaining files |
| `internet_researcher` | `web_search`, `web_fetch`, `artifact_read` | web research (see `internet`) |
| module areas | as the module defines | for example `xlibrary` (see `xlibrary`) |

Subagents cannot delegate or call memory tools. Eligible workers may receive
frozen task context and report lessons. Web researchers receive no memory. Each has its own transcript,
kept out of your context. Up to 8 can run under one agent at a time (see
`capacity`).

## Results

- Normal result: the work is done or reported.
- `yielded`: the subagent handed its detached jobs to you; their completions now
  come to you. Not a failure.
- `iteration_limit`: see `iteration-limit`.
- `lost`: AIIX restarted while it ran; subagents are never replayed. Start the task
  again if it is still needed.

## Changing areas

Areas are defined in the bundled `aiix/config/agent_areas.json` (name, description,
prompt, audiences `main`/`subagent`, tool groups, `max_iterations`,
`summary_budget`). It is part of the installation, not the workspace; new areas
normally come from modules (see `modules`).

The user can inspect and steer runtimes with `/runtime.list`,
`/runtime.status <id>`, `/runtime.cancel <id>`, and
`/runtime.instruction <id> <message>` (see `commands`).
