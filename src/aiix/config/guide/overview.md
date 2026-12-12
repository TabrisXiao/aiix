# Overview

AIIX is a local AI agent assistant. The user talks to it through one of two
frontends, both thin clients over the same in-process backend:

- `aiixc`: the plain terminal CLI.
- `aiix`: the Textual TUI (needs the `aiix[tui]` extra).

## Parts you work with

- **Session.** One conversation with its own workspace, agents, and transcripts,
  saved as one JSON file under `<workspace>/sessions/`. See `sessions`.
- **Main agent (you).** One per session. You answer the user, manage jobs,
  and delegate commands and code changes with `start_subagent`. Memory and topic
  tools depend on configuration. Use `aiix_guide` for AIIX questions.
- **Subagents.** One-shot workers with a task, their own transcript and a compact
  report. See `delegation`.
- **Shared runtimes.** One shell runtime, one internet runtime for the
  `internet_researcher`, and a tool runtime if the selected memory module needs
  one. See `shell`, `internet`, and `memory`.
- **Working area.** Chosen from the first message (triage) unless pinned. It picks
  your area prompt and the tool groups you may use. Main-agent areas: `general`,
  `software_engineering`, `code_review`, `research`, `local_operations`.
- **Engine.** Fixed when a session is created: `normal_engine` (one flat thread)
  or `topic_context_engine` (the conversation split into topics). See `topics`.
- **Modules.** Optional features, off by default. See `modules`.

## What the user controls, and how

- Settings: `<workspace>/config.json` (see `configuration`).
- Live actions: slash commands such as `/model`, `/secret.set`, `/status`,
  `/stop` (see `commands`).
- Approvals: tool calls that need confirmation show approve / deny / others.
  "Others" lets the user reject with written direction for you.
