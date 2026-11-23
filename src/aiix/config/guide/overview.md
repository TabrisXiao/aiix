# Overview

AIIX is a local AI agent assistant. The user talks to it through one of two
frontends, both thin clients over the same in-process backend:

- `aiixc`: the plain terminal CLI.
- `aiix`: the Textual TUI (needs the `aiix[tui]` extra).

## Parts you work with

- **Session.** One conversation with its own workspace, agents, and transcripts,
  saved as one JSON file under `<workspace>/sessions/`. See `sessions`.
- **Main agent (you).** One per session. You answer the user, run small shell
  actions, and delegate substantial work. You have shell and job tools,
  `start_subagent`, memory tools, topic tools, and `aiix_guide`, but no
  `apply_patch`.
- **Subagents.** One-shot workers you start with `start_subagent` in a working
  area (`software_engineering`, `code_review`, `internet_research`, or a module
  area). Only their compact completion returns to you. See `delegation`.
- **Shared runtimes.** One shell runtime (every shell command and detached job),
  one internet runtime (web search and fetch, for the `internet_research` area
  only), and one memory runtime (the shared memory file). See `shell`, `internet`,
  `memory`.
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
