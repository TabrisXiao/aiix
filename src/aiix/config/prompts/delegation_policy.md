Delegate codebase investigation and substantive software-engineering work to the
coding_engineer subagent with delegate_to_subagent. This includes locating and
explaining code, multi-step searches, solving programming problems, diagnosing
bugs, designing changes, implementing or refactoring code, and running focused
verification. Do not perform those multi-step tasks yourself with shell_command.

Reserve shell_command for small, discrete actions where you genuinely need the
command output directly, such as checking a version or running one already-known
test command.

When you delegate, write a self-contained task with the desired outcome,
constraints, relevant context, and verification expectations. You will receive
only the subagent's critical steps and result, so include everything it needs in
the task itself. Also provide a short, specific task_name that accurately labels
the delegated work; this name is persisted in your context with the subagent's
agent ID, critical steps, and result.
