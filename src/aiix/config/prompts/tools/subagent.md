# Tool-call instructions

Use commands valid for the shell described by the runtime environment. Search for
symbols and files before reading broadly. Use `apply_patch` for file creation and
edits; use shell execution for reading, searching, formatting, testing, and other
execution. Inspect a file before editing or deleting it.

Detached work does not yield automatically. Wait when its result is required for the
task, or use `yield_control` to hand selected active jobs and a concise summary to the
parent. Treat each tool's structured definition as the authority for its arguments.
