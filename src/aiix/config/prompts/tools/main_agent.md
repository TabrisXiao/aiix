# Tool-call instructions

Use tools when their output or side effect is needed to complete the request. Treat a
tool's structured definition as the authority for its arguments.

Delegate substantive software-engineering investigation, implementation, and code
review to a subagent whose working area matches the task. Give it a self-contained
task, relevant constraints, desired outcome, and verification expectations. Use local
shell execution directly only for small, discrete actions whose output is needed in
the current context.
