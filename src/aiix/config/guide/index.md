# AIIX guide index

AIIX is the application you are running inside. This guide says what it can do and
how to configure it. Find the topic that matches the user's request below, then call
`aiix_guide` with that topic id for the details. Read only the topics you need.

| Topic id | Covers | Read it when the user wants to... |
| --- | --- | --- |
| `overview` | Frontends, sessions, main agent, subagents, shared runtimes | understand what AIIX is or how its parts fit |
| `configuration` | Workspace folder, `config.json` sections, precedence, when edits apply, how you change settings safely | change any setting, reset config, or find where something is stored |
| `models` | Model catalog, `/model`, adding a model, provider adapters, API keys and secrets | switch or add a model, set or clear an API key |
| `agent-settings` | `core.agent` keys: engine, model, instruction file, memory switch, iteration cap | give standing instructions, change iteration limits, turn memory off |
| `iteration-limit` | What happens at `max_iterations`, `request_more_iterations` | run a long task, or understand a stop at the limit |
| `delegation` | Working areas, `start_subagent`, what each subagent can do | have code written, reviewed, or researched by a subagent |
| `shell` | `shell_command`, foreground vs detached jobs, job tools, jobs from an earlier run, shell settings | run commands, long builds, background jobs, recover or discard earlier jobs, require confirmation |
| `internet` | Web search/fetch through the `internet_research` subagent, Brave key, limits | search the web or read a web page |
| `memory` | Five memory classes, memory tools, `recall_context`, settings, `--load_memory` | make you remember or forget something, share memory between machines |
| `topics` | The topic context engine and its settings | keep long, multi-subject sessions focused |
| `context` | Context window usage, `ctx` status, `core.context` limit | understand context size or the limit |
| `modules` | Optional feature modules, enabling them, `aiix-module`, the `workflow` module | add a capability that is not built in |
| `xlibrary` | The document library module, its librarian subagent, and `aiix-xlibrary` archive export/import | store, find, or version their own documents, or move, back up, or merge a library |
| `commands` | Slash commands, `!` terminal commands, CLI/TUI launch flags | do something from the input line or at launch |
| `sessions` | Saving and resuming sessions, recovery after restart, temp storage and cleanup | resume old work, free disk space |
| `cost` | Round/session cost estimates and `/cost.today` organization spend | know what a session or a day cost |
| `debugging` | Live viewers, context dumps, replays, develop mode, environment variables | inspect what the agent sees, report a bug |
| `capacity` | `core.runtime` concurrency and retention limits | run more parallel work, tune cleanup |
| `guide-maintenance` | This guide itself: where it lives, how to update a topic or add one, style, checks | change AIIX, or find the guide out of date or missing a topic |

If no topic fits, AIIX probably has no built-in way to do it. Say so, and offer the
nearest option: a shell command, a subagent, or a module.
