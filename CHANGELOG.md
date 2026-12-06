# Changelog

## 1.0.0 (unreleased)

First release. AIIX is a local AI agent assistant: one in-process backend with a
Textual TUI (`aiix`) and a plain CLI (`aiixc`) as frontends.

### Agents and runtimes
- One orchestrator routes all work through addressed ports; runtimes report a
  four-state status (`idle`, `active`, `error`, `lost`).
- Main agents delegate to one-shot coding, research, and review subagents;
  subagents can hand detached jobs back with `yield_control`.
- Reaching the iteration cap triggers a self-check and a user-approved extension
  instead of a failure; stuck subagents hand control back to the main agent.
- Interactive tool approval choices, and a second message during a turn is
  queued as a safe-checkpoint instruction.

### Shell, internet, and jobs
- Shared shell runtime with durable background jobs, completion notices, and a
  startup monitor list that asks before recovering or discarding unfinished jobs.
- Security-bounded internet access (`web_search`, `web_fetch` with preview) for
  the internet-research subagent only.

### Context
- Every agent owns a context graph; job and subagent nodes fold into their
  anchors between turns.
- Optional topic context engine (`topic_context_engine`) with topic routing,
  subdivision, rollback, and curation.
- Context size limit with automatic staged compaction for both engines, and
  manual `/compact`.

### Memory
- Session-independent memory with five sliding-queue classes in one shared
  `memory.json` per workspace (`--load_memory` to pick another), an exclusive
  write lease, conversation recall, and a turn-end lesson sweep.

### Modules
- Optional feature-module system (`aiix-module`) with module agent areas, tools,
  runtimes, and shell guards.
- `xlibrary` document library module: store, search (including semantic),
  PDF/Word/OCR extraction, desks, librarian subagent, and portable archives
  (`aiix-xlibrary export|import`).
- `workflow` module with executable workflow graphs.

### Models and cost
- OpenAI (Chat Completions and Responses) and Anthropic adapters, selected per
  model in `core.models`; bundled catalog includes the GPT-5.6/6 families and
  Claude Opus 5.5, Sonnet 5.5, Haiku 5.5, Fable 5.1, and Fable 5.2.
- Round and session cost estimates, realized context usage (`ctx`, `/status`),
  and organization cost (`/cost.today`).

### Interface and tooling
- In-app AIIX guide (`aiix_guide` tool) so the agent knows what AIIX can do.
- Live context, memory, and library viewers (`/debug.context.show`,
  `/debug.memory.show`, `/debug.xlibrary.show`) and agent context dumps.
- Engine-selected TUI output views, output formatting for console-unsupported
  characters, and memory integration progress in both frontends.
- Deterministic mock-agent replays (`aiix --replay <path>`).
