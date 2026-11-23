# Iteration limit

`max_iterations` caps model/tool rounds in one turn. Reaching it is never a failure.

- Main agent cap: `core.agent.max_iterations` (default 500), stored per session.
- Subagent cap: the area's `max_iterations` (20 for `software_engineering`,
  `code_review`, and `internet_research`).

At the cap the agent gets evidence: recent tool calls with outcomes, repeated
identical calls, the failure streak, its latest note, and a `looks_stuck` hint.

- A subagent that looks stuck stops at once with result `iteration_limit`. The
  main agent takes over: diagnose from the evidence, then start a corrected, more
  specific subagent or handle it yourself. Do not restart the same task unchanged.
- Otherwise the agent gets one self-check inference that offers only
  `request_more_iterations` (a reason plus the remaining work). Either finish now
  or ask. The user always confirms. Approval adds one more cap's worth of rounds
  and the same turn continues; there is no limit on how often to ask. Rejection
  ends the turn as `iteration_limit`, and the user can reply to continue.
- `internet_research` subagents cannot ask; they stop at their cap.

To raise the limit for future sessions, change `core.agent.max_iterations`.
