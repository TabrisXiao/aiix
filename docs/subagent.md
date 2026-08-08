# aiix Subagent System Design

## 1. Purpose

This document defines the design for the `aiix` subagent system.

The goal is to keep the **major agent's model context tight and compact** by moving noisy, multi-step information-gathering work (file search, failed lookups, reading large file contents) out of the major agent's conversation and into a disposable subagent context. The major agent receives only a bounded summary of what the subagent found, never the search churn.

This document is design-only. It defines the mechanism, the isolation guarantees, the new modules, and a phased implementation plan so another agent or developer can pick up the work.

It builds on the existing architecture in [spec.md](C:/Users/Tabris/project/aiix/docs/spec.md) and the context-engineering direction in [ACE.md](C:/Users/Tabris/project/aiix/docs/ACE.md).

## 2. Problem Statement

When a user asks a question that requires reading the codebase ("where is X handled?"), the major agent currently has to call tools itself. That produces a long trail in the major conversation:

- search attempts that find nothing
- retries with different patterns
- full file contents, most of which is irrelevant to the final answer

All of this is fed back into the major agent's model context on every subsequent turn. It inflates token usage, buries the useful signal, and can degrade later reasoning. The investigative *process* is almost entirely waste once the *conclusion* is known.

## 3. Core Idea

There are two distinct "contexts" in the runtime, and this feature concerns only one of them.

1. **Major model conversation** — the `messages` list that `AgentRuntime` ([src/aiix/runtime/agent.py](C:/Users/Tabris/project/aiix/src/aiix/runtime/agent.py)) sends to the LLM each turn. This is what gets contaminated and what we must protect.
2. **Observability stream** — the `RuntimeEventSink` events and CLI/UI output. These may, and should, see every subagent step; that is useful for the user and for debugging and does not affect model reasoning.

The mechanism is therefore simple:

> A subagent runs its own model/tool loop in its own isolated conversation. The major agent invokes it through a single `delegate_to_subagent` tool call. A compact delegation record (task name plus subagent session ID), critical steps, and result cross back as one normal tool result. The detailed subagent conversation remains durable only under the subagent session and is never merged into the major conversation.

Everything else in this design follows from that one rule.

## 4. Confirmed Design Decisions

These were confirmed before writing this document.

- **Process model:** in-process nested loop. The subagent runs synchronously in the same backend process and reuses the existing runtime machinery. No subprocess transport in v1; no parallel subagents in v1.
- **Scope:** a general typed-subagent framework (registry + generic delegate tool + generic runner), populated with exactly one subagent type in v1: `coding_engineer`. Adding more types later is a JSON entry plus a prompt file, with no code refactor.
- **Tools:** no custom file tools. The subagent uses the existing `shell_command` tool ([src/aiix/runtime/shell_tool.py](C:/Users/Tabris/project/aiix/src/aiix/runtime/shell_tool.py)) for codebase work and verification. It can also solve conceptual coding tasks without a tool. The subagent is given an accurate OS/shell brief and chooses its own commands. A **shell policy layer** classifies read-only commands so they execute directly.
- **Observability:** subagent activity mirrors the major agent's full event set. Every run-status change, inference pass, tool call, tool stream chunk, and completion is communicated to the UI and logged in the CLI, tagged as nested under the delegating tool call.
- **Isolation strategy:** behavioral. Because both the major agent and the subagent hold `shell_command`, isolation rests on a prompt decision rule plus the delegate tool being the natural path for investigation (see Section 7).

## 5. High-Level Flow

```mermaid
flowchart TD
    U["User asks a code question"] --> MR["Major AgentRuntime loop"]
    MR --> MM["Model decides to delegate"]
    MM --> DT["Tool call: delegate_to_subagent(subagent_type, task_name, task)"]
    DT --> SR["SubagentRunner starts (own conversation)"]

    subgraph SUB["Subagent context (durable but isolated)"]
        SR --> SL["Subagent model/tool loop"]
        SL --> T1["shell_command: grep / dir / findstr ..."]
        T1 --> T2["shell_command: type / more (read targeted ranges)"]
        T2 --> SL
        SL --> SUM["Produce SubagentResult: session ID + critical steps + result"]
    end

    SUM --> TR["Build delegation record + critical steps + result"]
    TR --> MC["ONE durable tool message appended to major context"]
    MC --> MA["Major agent answers the user from the compact summary"]
```

Observability events (the subagent's full event stream plus `signal.subagent.*` brackets) flow to the UI/CLI in parallel. They never enter the major model conversation.

## 6. Major Loop Flow With Delegation

```mermaid
flowchart TD
    A["User message arrives"] --> B["Major loop builds context (ACE)"]
    B --> C["Call model with major tool set:\n delegate_to_subagent + shell_command"]
    C --> D{"Tool calls?"}
    D -- "No" --> E["Persist assistant reply, complete run"]
    D -- "delegate_to_subagent" --> F["Spawn SubagentRunner"]
    F --> G["Subagent loops on shell_command in isolated context"]
    G --> H["Subagent returns summary + references"]
    H --> I["Append ONE compact tool result to major conversation"]
    I --> B
    D -- "shell_command" --> J["Execute discrete action, append result"]
    J --> B
```

The major loop itself barely changes: `delegate_to_subagent` is a normal registered tool. The only new behavior is that its handler runs a nested loop instead of doing local work.

## 7. Context Isolation Strategy

The contamination vector is the **multi-step information-gathering loop**, not any one tool. Both the major agent and the subagent hold `shell_command`, so there is no structural tool barrier between them. Isolation is therefore behavioral, supported by ergonomics.

### 7.1 The Decision Rule (primary)

A new modular instruction (`delegation_policy`, see Section 11) is added to the major agent's instruction chain. It states the boundary explicitly:

- **Engineering work → subagent.** Codebase investigation and substantive coding tasks such as debugging, design, implementation, refactoring, and focused verification must be delegated via `delegate_to_subagent(coding_engineer, ...)`.
- **Discrete action → shell.** `shell_command` on the major agent is reserved for single, side-effecting actions the user explicitly requested (run tests, start a server, check a version) whose output is genuinely needed verbatim.

One-line rule: *substantive coding work goes to the subagent; a discrete action may use shell.*

### 7.2 Ergonomics (supporting)

`delegate_to_subagent` is a first-class tool with a clear description, and the `coding_engineer` subagent carries instructions for investigation, reasoning, implementation, and verification. Delegating is the path of least resistance for substantive software-engineering work.

### 7.3 Why Isolation Is Behavioral In v1

An earlier draft proposed giving the subagent dedicated read-only tools the major agent lacked, creating a structural barrier. That is dropped: everything those tools did is achievable with `shell_command`, and maintaining a second tool surface is not worth it. The consequence is that v1 isolation relies on the decision rule rather than a hard wall. If behavioral isolation proves insufficient in practice, the shell policy layer (Section 8.1) is the natural place to later add a nudge that defers investigation-shaped commands on the major agent toward delegation. That hardening is out of scope for v1.

### 7.4 Isolation Invariants

These must hold for the feature to deliver its benefit:

1. The subagent conversation is a local variable inside `SubagentRunner`. It is never merged into the major `conversation` list.
2. Only the model-supplied `task_name`, the subagent session ID as `agent_id`, bounded critical steps/result/references, and their delegation record cross the boundary, packaged as a single tool result.
3. The subagent never writes to the major session's message store; it does not call `SessionService.save_message` on the major session.
4. Recursion guard: the subagent tool set excludes `delegate_to_subagent`. No nested subagents in v1.

## 8. New And Changed Modules

### 8.1 New: shell policy layer

`src/aiix/runtime/tool_policy.py` (extend the existing policy seam)

The current `AllowAllToolCallPolicy` allows every call without confirmation. Add a `ShellCommandPolicy` that classifies a `shell_command` call:

- **Read-only / safe** (e.g. `dir`, `ls`, `type`, `cat`, `more`, `findstr`, `grep`, `rg`, `find`, `head`, `tail`, `where`, `Get-Content`, `Get-ChildItem`, `Select-String`, `tree`, `cd`-less inspection) with no output redirection or write operators → execute directly (`requires_confirmation=False`).
- **Side-effecting / destructive / uncertain** → `requires_confirmation=True`, so the call is gated once the interactive confirmation flow (dev-plan Task 11) lands. Until then this classification is advisory and can be logged.

Important environment note: the `shell_command` tool runs via `subprocess.Popen(command, shell=True)`. On Windows that is **cmd.exe**, not bash. The classifier's allowlist must match the *actual* shell, and the OS brief given to the subagent (Section 9) must name that shell so the subagent emits compatible commands. In v1 the brief can disagree with the executing shell; Section 15 proposes a single execution-shell source of truth that makes the tool, the brief, and the policy consistent.

The policy is shared by both the major runtime and the subagent runtime. For the subagent, it means its many read commands run without friction. For the major agent, a destructive action can be gated by the same rule.

Classification stays a small, well-commented allowlist with a conservative default (unknown → treat as side-effecting). It is for safety/friction, not for blocking the major agent from investigating.

### 8.2 New: subagent definitions and registry

`src/aiix/config/subagent_profiles.json` and `src/aiix/config/subagent_profiles.py`

Mirrors the existing agent-profile pattern in [src/aiix/config/agent_profiles.py](C:/Users/Tabris/project/aiix/src/aiix/config/agent_profiles.py) and [src/aiix/config/agent_profiles.json](C:/Users/Tabris/project/aiix/src/aiix/config/agent_profiles.json).

Each subagent profile defines:

- `subagent_type` — stable name, e.g. `coding_engineer`.
- `description` — tells the major agent *when* to delegate to this type (surfaced in the `delegate_to_subagent` tool schema).
- `instruction_names` — prompt chain resolved through `PromptCollection`.
- `max_iterations` — loop cap for the subagent.
- `summary_budget` — maximum characters of the result returned to the major agent.
- optional `model` — lets a subagent use a cheaper/faster model than the major session.

v1 ships one entry:

```json
[
  {
    "subagent_type": "coding_engineer",
    "description": "Handle codebase investigation and general coding work: explain code, solve programming problems, diagnose bugs, design changes, implement or refactor code, and run focused verification. Returns a compact engineering summary with references.",
    "instruction_names": ["core_identity", "coding_engineer"],
    "max_iterations": 20,
    "summary_budget": 6000
  }
]
```

The subagent's tool set is implicitly `shell_command` only; v1 does not need a per-profile tool-set field. A `tool_set` field can be added later if a subagent type needs a different surface.

### 8.3 New: the subagent wrapper (reusing `AgentRuntime`)

`src/aiix/runtime/subagent.py`

The subagent does **not** re-implement the model/tool loop. It reuses a normal `AgentRuntime` ([agent.py](C:/Users/Tabris/project/aiix/src/aiix/runtime/agent.py)), so context assembly, the tool loop, lifecycle events, the tool policy, and the injected environment brief all apply to subagents automatically. `SubagentService` is a thin wrapper that only does the subagent-specific work around that runtime.

```python
@dataclass(slots=True)
class SubagentResult:
    subagent_type: str
    success: bool
    result: str
    subagent_session_id: str | None = None
    critical_steps: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)  # e.g. ["agent.py:152"]
    confidence: float = 0.0  # clamped 0.0-1.0, mirroring TriageDecision.confidence
    tool_calls: int = 0
    error: str | None = None

class SubagentService:
    def __init__(self, subagent_runtime, session_service, profile_registry): ...
    def run(self, subagent_type, task, context_hints, session_config,
            event_sink, parent_session_id, parent_run_id, parent_tool_call_id):
        # 1. resolve the requested subagent profile
        # 2. build an isolated session config from the profile:
        #      instruction_names = profile chain, memory disabled,
        #      max_iterations = profile budget, provider/model/secret
        #      inherited from the parent session
        # 3. create_session(...) -> a fresh, isolated session; this also
        #      injects the environment heads-up as a system message
        # 4. emit signal.subagent.started (keyed by the subagent session id)
        # 5. subagent_runtime.run_message(subagent_session_id, task, event_sink)
        #      -> the reused loop drives inference/tools and emits the full
        #         lifecycle through the same event sink
        # 6. parse the final CRITICAL STEPS / RESULT / REFERENCES / CONFIDENCE reply
        #      (Section 8.9) into SubagentResult; truncate to summary_budget
        # 7. emit signal.subagent.completed / failed
```

Why this shape:

- **Reuse over duplication.** There is no second loop to keep in sync with `AgentRuntime`; new runtime features (better ACE context policies, streaming, richer events) reach subagents for free.
- **Customization by config.** A subagent's behavior is defined entirely by its profile-derived session config and tool set, not by a separate code path. Adding or tuning a subagent type is a JSON/prompt change.
- **Isolation preserved.** The subagent runs on its own session, so its detailed reasoning and tool activity are stored under that session and never enter the major conversation. Only the task/agent delegation record, critical steps, result, references, and confidence cross back through the delegate tool result. The environment heads-up (working directory, platform, shell) is injected into that session at creation via `format_runtime_environment_heads_up()`, so the subagent still gets an OS/shell brief without the wrapper assembling one by hand.
- **Memory off.** The subagent runtime is wired with `memory_service=None` and its session disables the memory flags, keeping it a stateless worker.

A subagent session is a durable side effect (it persists to storage like any session). This is intentional: it doubles as the "subagent transcript" store noted in Section 13, keyed by its own `session_id`, without touching the major session.

### 8.4 New: the delegate tool

`src/aiix/runtime/delegate_tool.py`

Builds the `delegate_to_subagent` `ToolDefinition` and its handler. The handler closes over the `SubagentRunner` factory (model gateway, prompt collection, subagent registry, shell tool registry, shell policy) captured at wiring time. Per-call correlation and the major event sink arrive through `ToolExecutionContext` (see 8.5).

Tool schema:

```json
{
  "name": "delegate_to_subagent",
  "description": "Delegate codebase investigation or a general coding task to a specialized subagent. Provide a short task_name for later context. Available subagent types: <generated from the registry descriptions>.",
  "input_schema": {
    "type": "object",
    "properties": {
      "subagent_type": {"type": "string", "enum": ["coding_engineer"]},
      "task_name": {"type": "string", "description": "Short, specific name for this delegated task."},
      "task": {"type": "string", "description": "Self-contained instruction for the subagent."},
      "context_hints": {"type": "string", "description": "Optional brief background to focus the subagent."}
    },
    "required": ["subagent_type", "task_name", "task"]
  }
}
```

The handler validates the arguments, then calls `SubagentService.run(...)`, passing the correlation and event sink it receives through `ToolExecutionContext` (Section 8.5). It returns a `ToolResult`:

```python
ToolResult(
    tool_name="delegate_to_subagent",
    success=result.success,
    output={
        "subagent_type": result.subagent_type,
        "task_name": resolved_task_name,
        "agent_id": result.subagent_session_id,
        "delegation_record": "delegate the <task_name> to the subagent (agent_id: <session_id>)",
        "critical_steps": result.critical_steps,
        "result": result.result,
        "references": result.references,
        "confidence": result.confidence,
    },
    error=result.error,
)
```

The tool result is the context-merge boundary. Because normal tool turns are
persisted, later major-agent turns retain both the exact delegation record and
the subagent's critical steps and result without importing its detailed transcript.

Because the major loop already serializes `ToolResult.to_dict()` into the tool message ([agent.py](C:/Users/Tabris/project/aiix/src/aiix/runtime/agent.py) line ~280), these fields flow into the major conversation with no change to the loop body.

### 8.5 Changed: tool execution context

`src/aiix/runtime/tool_registry.py`

`ToolExecutionContext` currently carries `tool_call_id`, `stream_id`, `emit_stream`. Add optional fields so the delegate handler can spawn a subagent and emit nested events:

- `event_sink: RuntimeEventSink | None`
- `session_id: str | None`
- `run_id: str | None`

These default to `None`, so existing tools (`shell_command`) are unaffected. `AgentRuntime._execute_tool_call` populates them when constructing the context.

### 8.6 Changed: tool registries and wiring

Because the subagent reuses `AgentRuntime`, wiring builds **two** runtime instances:

- **Major runtime** — tool registry of `delegate_to_subagent` + `shell_command`, memory enabled, the shared `ShellCommandPolicy`.
- **Subagent runtime** — tool registry of `shell_command` only (no delegate, per the recursion guard), `memory_service=None`, the same `ShellCommandPolicy`.

`src/aiix/bootstrap.py` ([build_application](C:/Users/Tabris/project/aiix/src/aiix/bootstrap.py)) constructs both runtimes, the subagent registry/profiles, and a `SubagentService` bound to the subagent runtime. The delegate tool is built from that service and registered into the major runtime's registry. `build_application` also accepts an optional `model_gateway` override so tests can inject a recording gateway shared by both runtimes.

### 8.7 Changed: subagent event parity (observability)

Subagent activity is surfaced to the UI/CLI using the **same event types the major agent emits**, because the subagent literally runs a reused `AgentRuntime`. No separate event adapter is needed: the delegate handler passes the major event sink straight into `subagent_runtime.run_message(...)`.

Emitted for each subagent run, in parallel with the major run:

- `signal.subagent.started` — bracket open, `source: "subagent"`: `{subagent_type, subagent_session_id, parent_run_id, parent_tool_call_id, task}` (new builder in [protocol.py](C:/Users/Tabris/project/aiix/src/aiix/domain/protocol.py)). Emitted before `run_message`, so it names the isolated session that the inner events will carry.
- The full inner lifecycle, from the reused runtime, carrying the subagent's own `session_id` and `run_id`:
  - `signal.run.status` (subagent run states)
  - `signal.agent.inference` (each subagent reasoning pass)
  - `signal.tool.call_requested` / `signal.tool.started` / `signal.tool.completed` / `signal.tool.failed` (every shell command the subagent runs)
  - `text/plain` stream frames for the subagent's shell stdout/stderr
- `signal.subagent.completed` / `signal.subagent.failed` — bracket close: `{subagent_type, subagent_session_id, parent_run_id, parent_tool_call_id, tool_calls, reference_count, confidence}` or `{... error}`.

Grouping: the `started` bracket announces `subagent_session_id`. Inner events for that subagent carry the same `session_id` (different from the major session), so a client groups and indents them under the delegate call by matching that id. None of this enters the major model conversation.

### 8.8 Changed: stdio sink and CLI

- `src/aiix/boundary/stdio_server.py`: `StdioRuntimeEventSink` implements the `on_subagent_*` methods to emit the `signal.subagent.*` brackets. The inner events already flow through the existing tool/run/inference emitters, carrying the subagent session id.
- `src/aiix_cli/renderer.py`: render subagent brackets as their own labeled lines and let inner tool/inference events render through the existing handlers, so the operator sees the subagent searching and reading in real time. Per the UI contract, unknown event types are already tolerated, so this is additive.

### 8.9 New: prompt files

Two prompt files are added to the collection ([src/aiix/config/prompts/](C:/Users/Tabris/project/aiix/src/aiix/config/prompts/)). Both follow the existing structured style of `triage_router.md`.

#### `coding_engineer.md` — the subagent role and behavior

This prompt defines who the subagent is, how it handles investigation and general coding work, its safety constraints, and the exact shape of its final answer. The runner parses the final sections (`CRITICAL STEPS` / `RESULT` / `REFERENCES` / `CONFIDENCE`) into `SubagentResult`. The source of truth is [coding_engineer.md](C:/Users/Tabris/project/aiix/src/aiix/config/prompts/coding_engineer.md).

```markdown
You are the aiix coding engineer, a subagent that handles codebase investigation
and general software-engineering tasks on behalf of the main agent.

Your job is to complete one self-contained coding task and return a compact,
actionable result. Tasks may include explanation, problem solving, diagnosis,
design, implementation, refactoring, and focused verification.

Working method:

- Solve conceptual coding problems directly when repository context is not needed.
- For repository work, use shell_command with commands valid for the shell named
  in the environment brief.
- Search before you read: locate candidates with a search command, then open
  only the relevant parts.
- Read narrowly. Prefer filtered or ranged reads over printing whole files, so
  large files do not flood your context.
- Iterate: form a hypothesis about where the answer is, check it, and refine
  until the answer is well supported or your step budget runs out.

Constraints:

- For implementation tasks, make the smallest coherent change, preserve unrelated
  work, and verify the result in proportion to risk.
- Stay within the working directory described in the environment brief unless the
  task explicitly requires otherwise.
- Do not invent file paths, symbols, or line numbers. Cite only what you actually
  observed in command output.

Final answer:

When the task is complete, stop calling tools and reply with exactly
these four sections:

CRITICAL STEPS:
- <a concise critical step, observed pattern, or hypothesis used>
- <another critical step, pattern, hypothesis, or verification outcome>

RESULT:
<a concise, self-contained engineering result, changes, verification, and caveats>

REFERENCES:
- <path:line> - <short note on what is there>
- <path:line> - <short note>

CONFIDENCE: <a number from 0.0 to 1.0 for how well the evidence supports your
answer>

Keep both sections tight. If you could not fully resolve the task, say what you
did find and what remains uncertain, and lower your confidence accordingly.
```

This prompt is chained after `core_identity` (`["core_identity", "coding_engineer"]`), so the subagent still inherits the shared aiix identity before its specialist role. The OS/shell brief from Section 9 is supplied separately as the seed user message, which is why the prompt refers to "the environment brief" rather than naming a specific shell.

The runner parses the four sections into `SubagentResult`: `CRITICAL STEPS` becomes a compact list of decision-relevant steps, patterns, and hypotheses; `RESULT` becomes `result`; each `REFERENCES` bullet becomes a `references` entry; and `CONFIDENCE` is parsed as a float and clamped to `0.0-1.0` (falling back to a default if absent or unparseable, the same way `AgentTriageService` handles it).

#### `delegation_policy.md` — the major-agent decision rule

Added to the default chain and the agent profiles so the major agent knows when to delegate (Section 7.1). Draft:

```markdown
Delegate codebase investigation and substantive software-engineering work to the
coding_engineer subagent with delegate_to_subagent. This includes explanation,
problem solving, diagnosis, design, implementation, refactoring, and focused
verification.

Reserve shell_command for discrete actions the user explicitly requested, such
as running tests, starting a server, or checking a version, where you genuinely
need the command output verbatim.

When you delegate, write a self-contained task with the desired outcome,
constraints, relevant context, and verification expectations. Also provide a
short, specific task_name that labels the durable delegation record.
```

### 8.10 Optional: session config knob

A `enable_subagents` boolean could be added to `default_session.json` and `PERSISTED_CONFIG_KEYS` in [session_config.py](C:/Users/Tabris/project/aiix/src/aiix/config/session_config.py) to allow turning delegation off. Optional for v1; default on.

## 9. Subagent Context Seeding

The subagent does **not** receive the major conversation history. Seeding happens through the isolated session `SubagentService` creates for it, so the same context path as any session produces:

1. **System prompt** — assembled by ACE from the isolated session's `instruction_names`, which the wrapper sets to the profile's chain (`core_identity` + `coding_engineer`).
2. **User message** — the `task` string supplied by the major agent's tool call, optionally followed by `context_hints`.
3. **OS/shell brief** — injected automatically as the session's start heads-up (`format_runtime_environment_heads_up()`), giving working directory, platform, and shell so the subagent emits valid commands (e.g. cmd.exe syntax on Windows). Today that helper reports a *login* shell hint that may differ from the executing shell; Section 15 makes this field authoritative.

Keeping the brief minimal is the point: the major agent (the LLM) is responsible for writing a self-contained `task`, which is itself a compact representation of intent. The provider/model/secret settings for the isolated session are inherited from the parent session so the subagent uses the same model access.

## 10. Budgets And Truncation

To keep both contexts bounded:

- The shell tool already imposes a 30s timeout; large outputs should be truncated in the subagent before being appended to its conversation (the `coding_engineer` prompt also steers toward bounded searches and ranged reads).
- The subagent loop is capped by `profile.max_iterations`.
- The returned result is truncated to `profile.summary_budget` characters.
- `references` is a short list of `path:line` strings, not file contents.

## 11. Example: End-To-End

1. User: "Where is the tool-call confirmation policy decided?"
2. Major agent model calls `delegate_to_subagent(subagent_type="coding_engineer", task_name="inspect tool-call confirmation", task="Find where tool-call confirmation is decided in the runtime and summarize the relevant files and functions.")`.
3. `SubagentService` creates an isolated session (seeded with the OS/shell brief) and runs the subagent runtime, which loops on `shell_command`: `findstr /s /n "requires_confirmation" src\*.py` → `type src\aiix\runtime\tool_policy.py` → ranged read around `_execute_tool_call` in `agent.py`. Every command and its stdout is streamed to the CLI/UI as nested subagent events.
4. Subagent returns: *"Confirmation is decided by `ToolCallPolicy.evaluate` in `tool_policy.py`; the default `AllowAllToolCallPolicy` never requires confirmation. The runtime consults it in `AgentRuntime._execute_tool_call` (`agent.py:335`) and pauses the run to `waiting_instruction` when confirmation is required."* references: `["tool_policy.py:46", "agent.py:335"]`.
5. The major conversation gains one durable tool message containing `delegate the inspect tool-call confirmation to the subagent (agent_id: <session_id>)`, the critical steps, and the result. All shell commands and their output stay in the isolated subagent session.
6. Major agent answers the user from the summary.

## 12. Phased Implementation Plan

A future task should implement in this order, keeping each step independently testable with the mock gateway (`AIIX_MODEL_BACKEND=mock`).

### Phase 1 — Shell policy layer
- Add `ShellCommandPolicy` (read-only classifier matching the actual shell) to `tool_policy.py`.
- Unit-test classification on representative read-only and side-effecting commands.

### Phase 2 — Subagent wrapper, registry, prompt
- Add `subagent_profiles.json` + `subagent_profiles.py`.
- Add `subagent.py` (`SubagentService`, `SubagentResult`) as a thin wrapper over a reused `AgentRuntime`: resolve profile, seed an isolated session, run, parse.
- Add `coding_engineer.md` prompt.
- Test the wrapper with a mock gateway scripted to run shell reads then summarize.

### Phase 3 — Delegate tool and wiring
- Extend `ToolExecutionContext` (optional event sink + correlation + session config).
- Add `delegate_tool.py`.
- Update `bootstrap.py` to build two `AgentRuntime` instances (major with delegate + shell; subagent shell-only, memory off), the `SubagentService`, and the shared policy.
- Add `delegation_policy.md` to the default and profile chains.

### Phase 4 — Event parity and rendering
- Add `signal.subagent.*` builders in `protocol.py` and `on_subagent_*` methods on the event sink.
- Emit the brackets from the stdio sink; inner events flow through the reused runtime carrying the subagent session id.
- Render subagent brackets in `cli.py`.

### Phase 5 — Smoke test and docs
- Add a mock-backed script under `scripts/` that runs a delegated investigation end to end and asserts (a) the major conversation grew by one tool message and (b) subagent events were emitted.
- Update `README.md` and the UI contract with the new events.

## 13. Future Extensions

- Additional subagent types via new JSON entries: a test-writer, a multi-file editor, a web-research subagent (paired with a future internet tool set per [ACE.md](C:/Users/Tabris/project/aiix/docs/ACE.md) §18.9).
- Parallel subagents once the in-process model is stable.
- A shell-policy nudge that defers investigation-shaped commands on the major agent toward delegation, if behavioral isolation proves insufficient.
- Subagent transcripts already persist as their own isolated sessions (a side effect of the reuse design); a follow-up could add explicit lifecycle/cleanup or a dedicated retention policy for them rather than leaving them alongside normal sessions.
- Promoting durable subagent findings into session memory through the ACE write path rather than only the major conversation.

## 14. Relationship To Existing Design

- This is a concrete instance of the tool-set thinking in [ACE.md](C:/Users/Tabris/project/aiix/docs/ACE.md): `delegate_to_subagent` is a coordination tool, and the subagent owns its shell capability under a policy.
- It reuses the "one core, multiple clients" principle from [spec.md](C:/Users/Tabris/project/aiix/docs/spec.md): the subagent reuses the same model gateway, prompt collection, shell tool, and event sink as the major loop.
- It keeps prompt assembly in the context-engineering layer and provider details in the model gateway, consistent with current module boundaries.

## 15. Execution Shell Consistency (Follow-Up)

This section is a follow-up enhancement, not part of the shipped v1. It fixes a real mismatch observed during implementation between the shell the brief advertises and the shell commands actually run in.

### 15.1 The Mismatch

`shell_command` ([src/aiix/runtime/shell_tool.py](C:/Users/Tabris/project/aiix/src/aiix/runtime/shell_tool.py)) executes via `subprocess.Popen(command, shell=True)`. The interpreter that actually runs the command is fixed by the platform:

- Windows → `cmd.exe` (from `%COMSPEC%`).
- POSIX → `/bin/sh` (Python uses `/bin/sh -c` when `shell=True`).

But the runtime brief reports `detect_shell_hint()` ([src/aiix/runtime/runtime_environment.py](C:/Users/Tabris/project/aiix/src/aiix/runtime/runtime_environment.py)), which prefers `$SHELL` — the user's *interactive login* shell (Git Bash `bash.exe`, zsh, fish, etc.). On this repo's Windows machine the brief reported `bash.exe` while commands executed in `cmd.exe`.

Why it matters for subagents specifically: the `coding_engineer` is told "use the shell named in the environment brief." If that name is wrong, it emits syntax for the wrong shell (`grep`, POSIX quoting, `ls`), the command fails, and the loop retries. The subagent context absorbs that failed-command churn, but it still burns the step budget and lowers answer quality — weakening the exact value the subagent exists to provide.

### 15.2 Idea: One Execution-Shell Source Of Truth

Introduce a single resolver, `resolve_execution_shell()`, that both the tool and the brief consume, so what we advertise always equals what we run.

```python
@dataclass(slots=True)
class ExecutionShell:
    kind: str          # "cmd" | "powershell" | "posix"
    executable: str    # resolved interpreter path
    display_name: str  # "cmd.exe", "PowerShell", "/bin/sh"
    command_flag: str  # "/c" or "-c"
```

Resolution order — deterministic, mirroring what `subprocess` actually does, with one explicit override:

1. `AIIX_SHELL` override (env var or session config: `cmd` | `powershell` | `posix`/`bash`).
2. Windows default → `cmd` from `%COMSPEC%` (what `shell=True` uses).
3. POSIX default → `/bin/sh` (what `shell=True` uses) — deliberately **not** the login `$SHELL`, which may be zsh/fish with different built-ins and quoting.

### 15.3 Wiring The Resolver

- **Shell tool** invokes the resolved interpreter explicitly instead of bare `shell=True`:
  `Popen([shell.executable, shell.command_flag, command], shell=False)`. Execution then provably equals what is reported, and the shell becomes selectable.
- **Environment brief** replaces the single ambiguous `shell` line with two fields:
  - `command_shell: <display_name>` — authoritative; the shell command syntax must target.
  - `login_shell_hint: <detect_shell_hint()>` — informational only, clearly labeled.
- **Subagent seed / `coding_engineer.md`** keys off `command_shell` ("emit commands valid for the command shell named in the environment brief"). The prompt already says "the shell named in the environment brief"; this just makes that name trustworthy.
- **`ShellCommandPolicy`** ([src/aiix/runtime/tool_policy.py](C:/Users/Tabris/project/aiix/src/aiix/runtime/tool_policy.py)) keeps its superset allowlist (cmd + Unix + PowerShell read cmdlets), so it stays tolerant, and may optionally scope classification to `shell.kind` once the active shell is known authoritatively.

### 15.4 Two Adoption Levels

- **Minimal (report-only):** resolve the shell the same way `subprocess` does and report it accurately; leave the tool on `shell=True`. Lowest risk; fixes the mismatch but cannot switch shells, and must take care to report `/bin/sh` (not `$SHELL`) on POSIX.
- **Full (resolve + invoke):** the tool launches the resolved interpreter explicitly and honors `AIIX_SHELL`. Guarantees report-equals-execution and unlocks running the explorer in, e.g., PowerShell or Git Bash on Windows so it can use richer read-only commands (`grep`, `findstr`, `Select-String`) that the policy already recognizes.

Recommended target: Full, with Minimal as an acceptable first step.

### 15.5 Consistency Invariant

The tool, the brief, and the policy must agree on the active shell. With the resolver as the single source, the invariant holds by construction: the tool executes in `shell.executable`, the brief advertises `shell.display_name`, and the policy classifies against the vocabulary for `shell.kind`.

### 15.6 Suggested Steps

1. Add `ExecutionShell` + `resolve_execution_shell()` to `runtime_environment.py`.
2. Switch `shell_command` to launch the resolved interpreter.
3. Split the brief into `command_shell` (authoritative) + `login_shell_hint` (informational).
4. Point `coding_engineer.md` at `command_shell`.
5. (Optional) Honor `AIIX_SHELL` and scope `ShellCommandPolicy` to `shell.kind`.
6. Extend `scripts/test_subagent_context.py` to assert the brief's `command_shell` matches the interpreter the tool actually used.
