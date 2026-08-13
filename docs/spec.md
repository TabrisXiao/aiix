# aiix Backend Architecture Frame

## 1. Purpose

This document defines the first architecture frame for `aiix`.

`aiix` is a backend-first AI agent assistant platform designed to help users handle many kinds of tasks through an LLM-backed agent runtime. The main product experience is chat-based, but the backend should also support a CLI client for testing, automation, and special operating modes.

This is intentionally a framing document. It defines boundaries, major modules, data ownership, and integration contracts so we can refine implementation details later without changing the overall shape.

This design is aligned with the `cliui` backend communication contract, especially:

- `C:\Users\Tabris\project\cliui\docs\backend-communication-guide.md`
- `C:\Users\Tabris\project\cliui\docs\event-schema.md`
- `C:\Users\Tabris\project\cliui\docs\backend-adapter-plan.md`

## 2. Design Goals

- Keep the backend usable by multiple clients, especially the separate UI and a local CLI.
- Make the UI/backend boundary explicit and stable.
- Center the system around an agent runtime that uses external LLM APIs as the reasoning backbone.
- Support callable backend functions/tools that the agent can use during a run.
- Support multiple sessions so users can switch topics safely.
- Persist local user personality/profile data and agent memory.
- Keep transport and client concerns separate from agent logic.
- Make it possible to add more transports, models, tools, and storage backends later.

## 3. Scope Boundary

### In Scope For `aiix`

- agent execution runtime
- session lifecycle management
- run lifecycle management
- conversation state management
- model provider integration
- tool and function execution
- backend-owned memory and user profile storage
- recovery metadata generation for session resume
- gateway contract handling for frontends
- CLI frontend built on the same orchestration layer
- local persistence for backend state

### Out Of Scope For `aiix`

- UI rendering, layout, and visual interaction design
- UI-only state such as panel layout, drafts, and local presentation behavior
- transport-specific logic leaking into core agent code
- direct embedding of business logic into the CLI shell

## 4. Architecture Principles

### One Core, Multiple Frontends

Every frontend uses the same orchestration layer. They differ only in how they turn
user intent into gateway requests and render the events that come back.

### One Gateway Conduit

The frontend/orchestration boundary is a single bidirectional conduit, `EventBus`,
carrying one message envelope and one request/signal/info lifecycle. The frontend
and the orchestration layer run in one process and share that conduit; a
separate-process client (such as `cliui`) connects by bridging the same conduit over
a wire. Either way the message contract is identical, so mock clients and the real
frontend stay compatible.

### Session-Centric Execution

Every user conversation belongs to a session. A session may contain multiple
turns, while one session-lifetime Agent Runtime owns their live execution. Session
state should be resumable and isolated from other sessions.

### Memory Is Layered

Short-lived run context, session conversation state, and long-term user memory should be separate concerns with different storage and retrieval rules.

### Storage Is Local By Default

Local persistence should be the default for backend state in the prototype. Cloud sync can be added later behind storage interfaces.

## 5. System Context

```mermaid
flowchart LR
    CLI["CLI wrapper<br/>input + renderer"] --> IP["Optional aiix_interface<br/>InterfaceProtocol + GatewayClient"]
    IP --> IO["EventBus<br/>gateway conduit"]
    UI["Separate UI Client<br/>cliui or future app"] -.->|transport bridge| IO
    IO --> APP["Orchestration Layer"]
    APP --> AGENT["Agent Runtime"]
    APP --> SESS["Session Service"]
    APP --> MEM["Memory Service"]
    APP --> TOOL["Tool Registry / Executor"]
    APP --> MODEL["Model Gateway"]
    AGENT -.->|request.tool.exec| IO
    SESS --> STORE["Local Storage"]
    MEM --> STORE
    TOOL --> EXT["Local / External Functions"]
    MODEL --> LLM["LLM Provider APIs"]
```

### 5.1 Architecture Layout Diagram

The diagram below shows the internal layout more explicitly, including the frontend,
the `EventBus` gateway conduit, the orchestration layer, the agent runtime, and
the pluggable storage module.

```mermaid
flowchart TB
    subgraph FRONTENDS["Frontend wrappers and clients"]
        CLI["CLI wrapper (in-process)"]
        TUI["TUI wrapper (target)"]
        UI["Custom UI adapter"]
    end

    subgraph TOOLKIT["Optional aiix_interface toolkit"]
        IP["InterfaceProtocol"]
        GC["GatewayClient"]
    end

    subgraph IO["EventBus — gateway conduit"]
        IN["input plane"]
        EM["emergency plane"]
        OUT["output plane"]
    end

    subgraph APP["Orchestration Layer"]
        DL["Dispatch loop"]
        SS["Session Service"]
        RS["Run Service"]
        CS["Conversation Service"]
        IS["Interaction Service"]
        RCS["Recovery Service"]
        ES["Gateway Event Sink"]
        TE["Tool Executor"]
    end

    subgraph RUNTIME["Agent Runtime (run-worker thread)"]
        TA["Triage Agent"]
        ORCH["Planner / Reasoning Loop"]
        ACE["Agentic Context Engineering"]
        MG["Model Gateway"]
        MR["Memory Retrieval"]
        TR["Tool Registry (definitions)"]
        TG["Tool Gateway (inversion)"]
    end

    subgraph STORAGE["Storage Module"]
        SP["Storage Provider"]
        SREP["Session Repository"]
        RREP["Run Repository"]
        MREP["Message Repository"]
        PREP["Profile Repository"]
        MEMREP["Memory Repository"]
        AST["Artifact Store"]
    end

    subgraph ADAPTERS["Storage Adapters"]
        SQLITE["SQLite Adapter"]
        FILES["Filesystem Adapter"]
        OTHER["Other Storage Adapter"]
    end

    subgraph EXTERNALS["External Systems"]
        LLM["LLM APIs"]
        TOOLS["Local / External Tools"]
    end

    CLI --> IP
    TUI --> IP
    IP --> GC
    GC --> IN
    GC --> EM
    OUT --> CLI
    OUT --> TUI
    UI -.->|transport bridge| IN
    OUT -.-> UI

    IN --> DL
    EM --> DL
    DL --> SS
    DL --> RS
    DL --> TE
    DL -->|run.message| ORCH
    ES --> OUT

    SS --> CS
    SS --> RCS
    RS --> TA
    RS --> ORCH
    CS --> ORCH

    TA --> MG
    TA --> ACE
    ORCH --> ACE
    ACE --> MG
    ACE --> MR
    ORCH --> TR
    ORCH -->|request.tool.exec| TG
    TG --> IN
    TE --> TOOLS
    TE --> ES
    MG --> LLM

    SS --> SREP
    RS --> RREP
    CS --> MREP
    RCS --> SREP
    MR --> PREP
    MR --> MEMREP

    SREP --> SP
    RREP --> SP
    MREP --> SP
    PREP --> SP
    MEMREP --> SP
    AST --> SP

    SP --> SQLITE
    SP --> FILES
    SP --> OTHER
```

### 5.2 Reading The Diagram

- the repository's CLI/TUI wrappers compose the optional `aiix_interface`
  toolkit; a custom frontend may instead provide its own contract adapter
- every frontend reaches the orchestration layer through the same `EventBus`
  conduit: user turns and interrupts go in on the input/emergency planes, and all
  results come back on the output plane
- the orchestration layer's dispatch loop delegates reasoning work to the agent
  runtime on a per-run worker thread
- the runtime does not run tools itself: it raises `request.tool.exec` back onto the
  conduit and the orchestration layer's tool executor runs them (and holds the
  interrupt/kill handle)
- the runtime talks to LLM APIs, but never directly to frontend code
- all persistence goes through the storage module and its repository contracts
- the storage provider selects concrete adapters such as filesystem, SQLite, or another backend later
- runtime and orchestration events return through the gateway event sink onto the
  output plane, which the frontend renders

## 6. High-Level Module Design

The shape is a layered backend with a thin frontend, one gateway conduit, and the
orchestration layer that owns the services and hosts the runtime.

The seven major units—`EventBus`, orchestrator, agent runtime, storage service,
memory system, model gateway, and tool runtime—share the `AiixUnit` lifecycle:
`check_status()` returns `Good`, `None`, or `Error` plus an error message;
`start()`/`stop()` manage the unit; and `reset()` performs a stop/start restart.
Backend status replies include a per-unit health map.

### 6.1 Frontend and the Gateway Conduit

A frontend owns presentation and translates user intent into the typed
`EventContract`. It may implement that adapter itself or compose the optional
`aiix_interface` toolkit.

- Reference frontend wrappers (the CLI and TUI in this repository)
  - composes `InterfaceProtocol` instead of implementing another text parser or
    built-in command system
  - calls `InterfaceProtocol.handle_input()` for plain text, dotted `/commands`,
    local `!terminal` commands, and escapes
  - handles explicit toolkit response directives such as `quit`, `clear`, and
    `confirm`
  - resolves toolkit confirmation continuations by opaque ID
  - renders `InterfaceResponse`, backend `Event`, and stream output
  - holds no agent, session, or backend orchestration logic
- Custom frontend
  - may use `aiix_interface`, replace part of it, or implement its own adapter
  - must still send and consume the typed `EventContract`
  - must not depend on backend implementation internals
- `GatewayClient`
  - builds typed events with `source: FRONTEND` and stable `request_id`
  - puts chat/lifecycle requests on the **input plane** and interrupts on the
    **emergency plane**
  - owns correlation plus frontend-side session, run, model, and credential state
- `EventBus` (the gateway conduit)
  - the single seam every message crosses, in both directions (see §13)
  - three planes: input, emergency (preemptive), output
  - the same contract a future separate-process UI would bridge over a wire

### 6.2 Orchestration Layer

This layer owns use cases and orchestration, and hosts the agent runtime. It is the
always-on communication center (see §6.2.1).

Modules:

- `Session Service`
  - create, restore, switch, and stop sessions
  - maintain session metadata and active session pointers
- `Run Service`
  - create and track a run inside a session
  - expose run state transitions such as `starting`, `running`, `waiting`, `interrupted`, `completed`, `failed`
- `Conversation Service`
  - manage ordered messages and backend-visible context
  - provide session history and conversation state to the agent runtime
- `Interaction Service`
  - surface confirmations or follow-up questions from the agent to the client
  - coordinate tool-call approval requests and UI replies
- `Recovery Service`
  - produce durable session metadata for resume
  - restore backend state from stored recovery payloads
- `Gateway Event Sink`
  - translate structured runtime events into protocol messages on the conduit's
    output plane (the outbound half of `EventBus`)
- `Tool Executor`
  - execute the tools the runtime requests via `request.tool.exec`, stream their
    stdout/stderr, and hold the live-subprocess handle so a run stop can kill them
- `Orchestrator` (the always-on communication center)
  - the module that binds the services above into one live dispatch loop
  - hosts the agent runtime and mediates every message between the frontend and the
    runtime
  - always listening: services fast requests inline and offloads each run onto a
    worker thread, so it never blocks on an in-flight run
  - see §6.2.1 for the concurrency model this enables

### 6.2.1 Always-On Orchestration Layer

The orchestration layer is the **communication center** between the frontend and the
agent runtime. It hosts the runtime and stays responsive at all times: it can
receive input at any moment and take the required action, even while a previous run
is still executing.

Each session has a session-lifetime main Agent Runtime and Standby Tool Runtime,
both implemented by the reusable `RuntimeObject` wrapper. The wrapper owns worker
supervision, status, cancellation, instruction queues, and transient operations.
The orchestrator owns and indexes every runtime object, but the dispatch loop never
blocks on its work.

Cross-runtime status, cancellation, instruction, and signed-result delivery uses
the orchestrator-owned `RuntimeRouter`. It validates runtime identity and session
scope, resolves live state through `RuntimeRegistry`, and falls back to the
minimal durable `RuntimeRecord` for terminal status queries. Results remain
transient in the requesting runtime and are not copied into lifecycle records.
The same router backs typed frontend `request.runtime.*` adapters. CLI and TUI can
list the session runtime tree, query live or durable state, cancel work, send an
Agent Runtime instruction, and opt into lifecycle updates without receiving
internal runtime objects or bypassing the event contract.

`RuntimeScheduler` is the infrastructure admission boundary. Before a wrapper is
published or an operation thread/artifact is created, it acquires a lease under
global, per-session, per-parent-child, Standby Tool, per-tool, and per-provider
limits. Admission is nonblocking on the orchestrator path and returns a typed,
retryable rejection on saturation. Callers that are already off the dispatch
loop may opt into the bounded scheduler wait queue with a separate admission
timeout. The scheduler counts resources only; request dependencies and group
failure policy remain inside the requesting RuntimeObject. Runtime instruction
and signed-request mailboxes are bounded independently.

`RuntimeRetentionManager` is the lifecycle-storage boundary. It periodically
removes only still-terminal lifecycle records and inactive artifacts under the
reserved `temp/operations` and `temp/jobs` roots. Record age/count and artifact
age/byte quotas are configured under `core.runtime.retention`. Live registry IDs,
currently active operation directories, nonterminal job manifests, corrupt job
artifacts, and any path outside those two reserved roots are never deleted. If
protected data alone exceeds a byte quota, health reports the shortfall instead
of weakening those protections.

Before a workspace reports ready, `RuntimeRegistry` reconciles records left
nonterminal by a prior process. Orphaned records are first persisted as `lost`.
The session records bounded recovery facts, then non-stopped sessions recreate
their stable main-agent and Standby Tool hosts as fresh `idle` wrappers.
One-shot subagents and ordinary in-process work remain `lost`; AIIX never blindly
replays an ambiguous provider or tool operation. A detached shell Job Runtime is
the exception because its separate supervisor owns a durable manifest,
heartbeat, process tree, and logs. Healthy supervisors are reattached before
workspace admission; stale ones become `lost`.

Responsibilities:

- read inbound requests from the `EventBus` conduit — **emergency plane first,
  then input** — through one dispatch loop
- push protocol messages back onto the conduit's output plane through the
  `Gateway Event Sink`
- dispatch each request to the right service or persistent runtime object
- own runtime creation, indexing, routing, and shutdown

Concurrency model:

- **One dispatch loop, runtime-owned workers.** Fast requests are serviced inline.
  Agent and tool workers are created and supervised by their `RuntimeObject`, not
  by the orchestrator.
- **One session-lifetime agent runtime.** A second `request.run.message` during an
  active turn is accepted as an ordered instruction. It is applied at the next
  agent-safe checkpoint and has its own `signal.agent.instruction` lifecycle.
- **Persistent Standby Tool Runtime.** An agent emits a signed `request.tool.exec`.
  The orchestrator routes it to the session's Standby Tool Runtime, which runs it
  as a transient operation. The requesting runtime owns the wait and response in
  its `RuntimeRequestController`; no global waiter exists. A normal tool call has
  no separate runtime record.
- **One-shot Subagent Runtimes.** Delegation creates a child `RuntimeObject`
  parented to the requesting Agent Runtime. Completion or failure is dispatched to
  the waiting operation, the live wrapper is removed, and its minimal terminal
  lifecycle record remains available for status inspection.
- **Supervisor-backed Job Runtimes.** Every shell command gets a child Job
  Runtime and an atomic spool under `temp/jobs/<runtime_id>`. Foreground mode
  waits for its one terminal result and streams output. `mode: "job"` returns the
  runtime ID immediately; status, bounded wait, paged log read, and process-tree
  cancellation are explicit tools. Detached jobs survive ordinary AIIX shutdown
  and reattach on startup. Session stop or explicit job cancel terminates them.
  Required manifest reads retry short atomic-replace sharing/decode windows; a
  failed foreground monitor cancels and settles any still-live process before
  returning, so foreground work cannot silently become detached work. Shell
  stdin is disabled; on Windows, multiline commands are materialized as a `.cmd`
  file so batch blocks cannot return a false zero exit without executing. Both
  the tool description and new-session environment brief advertise the
  non-interactive stdin constraint.
- **Exclusive by default.** Tool operations may be dispatched together, but each
  tool definition is exclusive unless its `concurrency_class` opts into another
  class. `shell_command` explicitly opts into the parallel class, allowing an
  independent group of commands to run concurrently. Independent groups wait for
  all responses. Dependency-bearing plans stay
  with the requesting runtime, whose controller can cancel dependents or siblings
  without asking the orchestrator to infer their relationship.
- **Interrupt while running.** `request.run.stop` arrives on the emergency plane and
  is drained ahead of queued input. It signals the run's `CancellationToken`, which
  unwinds the run loop at its next safe checkpoint (never mid-write) *and* lets a
  live shell subprocess be killed at once.
- **Parallel independent services.** Requests that do not touch a busy session's run
  are answered immediately, in parallel with the active run.
- **Immediate status, checkpointed instructions.** `RuntimeObject.check_status()`
  reads wrapper state at any time. Ordinary instructions are accepted immediately
  but cannot mutate an already in-flight provider request.
- **Asynchronous frontend runtime inspection.** `/runtime.*` commands enqueue a
  typed request and return immediately; the renderer consumes its correlated
  `info.runtime.*` or `signal.runtime.*` result. Runtime cancellation shares the
  emergency plane. Lifecycle updates are emitted only for an explicit
  per-runtime or whole-session watch subscription.
- **Serialized output.** The output plane remains a single renderer queue.
- **Bounded admission.** Runtime and operation leases prevent unbounded wrapper,
  worker, tool/provider, or child creation. A rejected request creates no worker,
  operation artifact, or new runtime lifecycle record.
- **Safe retention.** A periodic janitor enforces terminal-record and reserved-temp
  quotas. Repository deletion rechecks terminal status atomically, and recursive
  artifact deletion verifies the resolved target remains below its exact reserved
  root.

```mermaid
flowchart TB
    subgraph CORE["Orchestration Layer (always listening)"]
        DL["dispatch loop<br/>read_next: emergency, then input"]
        RR["Runtime registry<br/>orchestrator-owned objects"]
        AR["Agent RuntimeObject<br/>session lifetime"]
        TR["Standby Tool RuntimeObject<br/>signed operations"]
        ES["Gateway Event Sink"]
    end
    IN["EventBus input"] --> DL
    EM["EventBus emergency"] --> DL
    DL -->|"status / secret / session"| ES
    DL --> RR
    RR --> AR
    RR --> TR
    AR -.->|"signed request.tool.exec"| IN
    DL -->|"route tool.exec"| TR
    DL -->|"run.stop -> cancel"| AR
    AR --> ES
    TR --> ES
    ES --> OUT["EventBus output"]
```

Cooperative cancellation:

- interruption is cooperative, not a forced kill of the run loop, so backend state
  stays consistent: the runtime polls a `CancellationToken` between iterations, after
  each model call, and before each tool call
- the same token is shared into tool execution, so a live shell command's watchdog
  kills its subprocess the instant the token is cancelled
- the token is threaded into delegated subagent turns, so stopping the major turn also
  unwinds in-flight subagent work at its next checkpoint

### 6.3 Agent Runtime Layer

This layer performs actual agent work.

Modules:

- `Planner / Reasoning Loop`
  - decides the next step in a run
  - calls the model
  - decides whether to answer directly, call a function, or request user interaction
  - runs as a supervised operation in the session-lifetime Agent RuntimeObject
- `Triage Agent`
  - classifies the first user request in a new session against a fixed set of candidate agent categories
  - selects the instruction chain that should configure the session
  - proposes a session title and updates session metadata before the normal runtime loop begins
- `Agentic Context Engineering`
  - assembles the final model-facing context for each model call
  - adjusts context based on the current request, prior responses, tool results, and future memory retrieval
  - manages the instruction stack used for chat, including backend default instructions, runtime heads-up context, and user-defined system prompts
  - keeps prompt construction separate from both persistence and provider adapters
- `Model Gateway`
  - one interface for LLM APIs
  - supports provider-specific adapters later
  - handles retries, timeouts, streaming, and usage capture
- `Tool Registry`
  - exposes available functions/tools with schemas, permissions, and execution policies
  - the runtime holds the tool *definitions* it advertises to the model
- `Tool Call Policy`
  - decides whether a requested tool call needs confirmation before execution
  - keeps approval rules separate from transport and tool implementation
- `Tool Gateway`
  - the runtime does not execute tools itself: it raises `request.tool.exec` onto the
    `EventBus` conduit (`source: "agent_runtime"`) and blocks for the result
  - internal correlation is exactly `(source_runtime_id, signature)`; the
    orchestrator delivers the response to the source runtime without retaining it
  - every agent turn requires an orchestrator-assigned runtime ID and configured
    gateway; there is no local execution path
- `Tool Executor` (in the orchestration layer)
  - executes the requested functions and returns normalized results to the runtime
  - emits tool lifecycle events and streams stdout/stderr, and holds the live
    subprocess handle so an interrupt can kill a running command
- `Memory Retrieval`
  - fetches relevant long-term memory and user profile context before or during runs

### 6.3.1 Agent Runtime Workflow

The diagram below shows the main runtime loop for one user message.

```mermaid
flowchart TD
    A["User message arrives"] --> B["Load session config and session history"]
    B --> C{"Session already classified?"}
    C -- "No" --> D["Run triage agent"]
    D --> E["Update session title and instruction chain"]
    C -- "Yes" --> F["Start run"]
    E --> F
    F --> G["Agentic Context Engineering assembles model context"]
    G --> H["Call model"]
    H --> I{"Model requests tool calls?"}

    I -- "No" --> J["Persist assistant response"]
    J --> K["Mark run completed"]
    K --> L["Return final response to UI"]

    I -- "Yes" --> M["Persist assistant tool-call turn in working conversation"]
    M --> N["Emit tool call requested event"]
    N --> O{"Tool confirmation required?"}

    O -- "No" --> P["Execute tool"]
    O -- "Yes" --> Q["Set run status to waiting_instruction"]
    Q --> R["Wait for UI confirmation"]
    R --> S{"Approved?"}
    S -- "No" --> T["Create rejected tool result"]
    S -- "Yes" --> P

    P --> U["Stream stdout/stderr to UI if available"]
    U --> V{"Tool succeeded?"}
    V -- "Yes" --> W["Emit tool completed event"]
    V -- "No" --> X["Emit tool failed event"]

    W --> Y["Append tool result to conversation"]
    X --> Y
    T --> Y

    Y --> Z["Update run status to running"]
    Z --> AA{"Iteration limit reached?"}
    AA -- "No" --> G
    AA -- "Yes" --> AB["Fail run with max-iteration error"]
```

The `Agentic Context Engineering` step is where the runtime should:

- merge backend default instructions with session-specific instructions
- load any user-defined system prompt configured for the session
- inject backend-generated runtime environment heads-up context
- later inject memory-derived context or other request-specific context blocks
- trim, reorder, or summarize context when the working context needs adjustment before the next model call

The `Triage Agent` step is where the runtime should:

- look at the first user request in a new session
- choose one category from a fixed internal candidate list
- map that category to a dedicated instruction chain
- propose a short session title
- update the session before the first normal agent response
- keep that selected category on the session until a future explicit agent-change action replaces it

### 6.4 Infrastructure Layer

This layer owns persistence and external integrations.

Modules:

- `Session Store`
- `Message Store`
- `Memory Store`
- `User Profile Store`
- `Model Provider Adapters`
- `Tool Adapters`
- `Secret Store`
- `Logging / Metrics`

## 7. Recommended Logical Components

### 7.1 Gateway Contract

The gateway contract is the set of messages that cross the `EventBus` conduit,
aligned with the `cliui` docs. The orchestration layer's dispatch loop is its
backend-facing implementation.

Messages fall into four families by role:

- **`request.*`** — inbound: a party asks the orchestrator to act (frontend turns;
  the runtime's `request.tool.exec`).
- **`signal.*`** — outbound **workflow-activity indicators**: the orchestrator's
  internal communication and workflow tracing surfaced to observers — handshakes
  (`accepted`/`busy`/`error`), status/lifecycle enums (`run.status`,
  `session.status`, …), and progress (`agent.inference`, `tool.*`, `subagent.*`). A
  signal indicates *what the workflow is doing*, not the substantive result.
- **`info.*`** — outbound **content carriers**: the actual message/content the
  client consumes as the result — today `info.run.response` (the assistant's
  answer). Not an indicator, so not a signal.
- **`stream.chunk`** — outbound streamed tool stdout/stderr on the stream plane.

Responsibilities:

- accept `request.*` messages from the conduit's input/emergency planes
- return exactly one first response:
  - `signal.accepted`
  - `signal.busy` (for an incompatible operation that cannot be admitted)
  - or `signal.error`
- emit follow-up `signal.*` (workflow indicators), `info.*` (content results), and
  stream chunks only after acceptance, on the
  output plane
- keep request correlation stable, and honor the `source` signature on inbound
  messages (`frontend`, `agent_runtime`)
- stay conduit-agnostic internally (in-process today, a transport bridge later)

The contract supports at least:

- `request.backend.status_check`
- `request.run.message`
- `request.run.stop` (emergency plane)
- `request.tool.confirm`
- `request.tool.exec` (internal: runtime → orchestrator)
- `request.session.create`
- `request.session.create_with_metadata`
- `request.session.stop`

### 7.2 CLI Frontend

The CLI is a thin wrapper around `InterfaceProtocol` and `GatewayClient`. It hosts
the orchestration layer in-process; the composed toolkit drives that layer through
the `EventBus` conduit.

Suggested CLI responsibilities:

- create or list sessions
- switch active session
- send a user message
- stream assistant output in terminal form
- show tool call progress and stream tool output
- stop an active run (via the emergency plane)
- inspect basic status

The CLI should not bypass session, memory, or recovery logic, and holds no agent,
transport, parser, command, or correlation logic of its own. Its wrapper collects
input, honors toolkit directives, and renders the conduit's output plane through a
single printer.

### 7.3 Session Service

The session service is the backend authority for topic separation.

Responsibilities:

- assign session identifiers
- keep active/inactive session state
- support switching between sessions cleanly
- provide session summaries for listing
- coordinate recovery state for resume
- own session configuration and apply UI-provided config overrides safely

Each session should own:

- session metadata
- session configuration
- message history references
- last known recovery payload
- latest run summary

### 7.4 Memory Service

The memory service should separate user profile from accumulated agent memory.

Recommended memory domains:

- `User Profile`
  - stable preferences, personality traits, writing style, constraints, defaults
- `Session Memory`
  - topic-local memory for one session
- `Long-Term Agent Memory`
  - reusable facts or learned preferences across sessions

Responsibilities:

- store new memory records
- retrieve relevant memory by session and/or user
- maintain memory quality and freshness rules
- keep memory injection bounded so prompts do not grow without control

### 7.5 Tool Registry And Executor

The agent should use a defined set of callable backend functions.

Each function/tool should have:

- stable identifier
- description
- input schema
- execution policy
- confirmation policy
- result format
- error mapping rules

The executor should return normalized results so the agent runtime does not depend on tool-specific response shapes.

The executor should also support:

- a tool lifecycle event stream
- optional stdout/stderr stream channels
- a pause point before execution when confirmation is required

Prototype tools:

- `shell_command`
  - executes one local shell command and streams stdout/stderr
- `apply_patch`
  - creates, updates, or deletes files through a context-aware structured patch
  - confines relative paths to the active agent workspace
  - validates every operation and hunk before beginning filesystem mutation

Runtime environment facts such as OS, platform, shell hint, Python version, and current working directory are injected as session context at creation time instead of being exposed as a model-callable tool.

### 7.6 Agentic Context Engineering

The agentic context engineering layer is responsible for building the final model-facing context for each inference step.

Purpose:

- keep context construction out of the model gateway
- keep instruction management out of the planner and storage layers
- make future memory injection, prompt tuning, and context-window policies easier to evolve

Core responsibilities:

- assemble the effective instruction stack for the run
- combine backend default system instructions with named internal instruction files
- support loading a user-defined system prompt before chat begins
- inject backend-generated runtime environment heads-up context
- decide which session history, tool results, and future memory snippets should be included in the next model call
- adjust context between iterations based on the latest model response, tool results, and run state
- apply truncation, summarization, or selection rules when the context grows too large

Recommended internal subunits:

- `Instruction Manager`
  - owns instruction layering and merge order
  - resolves internal prompt names from the backend prompt collection
  - chains selected prompt files and user-defined prompt content into one effective system prompt
- `Context Assembler`
  - builds the actual message list sent to the model
  - inserts runtime heads-up context, conversation history, tool results, and future memory context
- `Context Policy`
  - decides what to keep, trim, summarize, or delay when the working context needs adjustment

Internal prompt collection:

- the backend should keep reusable instructions under a config prompt collection such as `src/aiix/config/prompts/`
- each instruction should be stored as one `.md` file with a stable instruction name derived from the filename
- session config should reference these instructions by name rather than storing full backend prompt text directly
- the context engineering layer should load and chain the selected instruction files in order for each request
- this keeps backend-authored instructions versioned and editable without rewriting session history

Agent profile collection:

- the backend should keep a fixed list of candidate agent categories in an internal profile registry
- each profile should define:
  - stable category name
  - short classification description
  - ordered instruction names for the prompt chain
- the triage agent should classify only from this fixed candidate list
- the selected profile should be persisted on the session as the working agent category

Recommended instruction order:

1. backend-selected internal instruction files from the prompt collection
2. user-defined system prompt for the session
3. backend-generated runtime environment heads-up context
4. selected conversation history and tool results
5. future memory-derived context blocks when enabled

Rules:

- the layer should produce one clear model-facing context output for each inference call
- it should be allowed to change the context between iterations without rewriting stored session history
- user-defined prompt content should be treated as session configuration, not as a transport concern
- backend-authored default instructions should be selected by name from the internal prompt collection
- the model gateway should receive already-prepared messages and should not own prompt assembly logic

### 7.7 Model Gateway

The model gateway is the abstraction around LLM providers.

Responsibilities:

- submit prompts/messages to provider APIs
- support streaming responses
- normalize provider output into internal runtime events
- keep provider-specific code outside the agent core

The routing gateway currently supports OpenAI chat completions and Anthropic's
Messages API. Both adapters normalize text, tool calls, tool results, and usage
into the same runtime models, keeping session and tool orchestration independent
of the selected vendor.

### 7.8 Secret Store

Secrets such as API keys should live behind a dedicated in-memory module, not inside the normal storage layer.

Responsibilities:

- keep secrets available during the current backend process lifetime
- provide secrets to modules such as the model gateway when needed
- avoid writing raw secret values to filesystem storage, logs, or protocol events
- support later replacement with OS-backed secure storage without changing application services

Recommended rules:

- keep secrets in memory only for the prototype
- identify secrets by stable keys such as `openai_api_key` and `claude_api_key`
- return masked values only when a client needs confirmation that a secret exists
- clear secrets when the backend process exits or when a client explicitly removes them
- do not include secrets inside session recovery payloads
- do not store secrets inside session, profile, or memory records

### 7.9 Session Configuration

Each session should have a backend-owned session configuration object.

Purpose:

- define which provider the session uses
- define which model the runtime should call
- define runtime behavior such as instruction layering and iteration limits
- accept UI overrides without forcing the UI to manage backend defaults itself

Recommended fields:

- `model`
  - model identifier for the backend model provider
- `agent_category`
  - selected triage category for the session, or `custom` when explicit instruction names are supplied directly
- `instruction_names`
  - ordered list of internal prompt instruction names selected from the backend prompt collection
- `user_system_prompt`
  - user-defined prompt loaded by the context engineering layer before normal chat turns
- `enable_session_memory`
  - whether simple session-memory retrieval and write behavior are enabled for this session
- `enable_user_profile_memory`
  - whether user-profile memory retrieval is enabled
- `enable_long_term_memory`
  - whether long-term memory retrieval is enabled
- `max_iterations`
  - maximum number of model/tool loop iterations for one run

Prototype rules:

- the backend ships one default session config JSON file
- `core.models` is an ordered object mapping model names to `adapter_type` and
  `credential_name`; the selected session `model` must exist in this catalog
- stored agent adapter/credential fields are inspection snapshots derived from
  that catalog and are synchronized on startup; they cannot override the current
  catalog or resurrect a removed adapter alias
- OpenAI models select their endpoint adapter explicitly:
  `openai_chat_completion` uses `/v1/chat/completions`, while `openai_response`
  uses `/v1/responses`; adapter names are strict and have no aliases
- provider credentials are resolved from the selected catalog entry rather than
  duplicated in `core.agent`
- if the UI sends no `session_config`, the backend uses the default config
- if the UI sends `session_config`, the backend merges it over the default config
- if the UI sends a raw `api_key`, the backend moves it into the secret store and does not persist it in the session record
- only safe config fields are written to storage
- when a session is created, the backend stores a generated `system` message containing non-sensitive runtime environment heads-up information
- the runtime environment heads-up must not list available tools because tool availability is already sent through model tool schemas
- prompt layering should be handled by the agentic context engineering layer, not by the transport boundary
- backend default instructions should live in markdown files under the internal prompt collection, not as inline strings in the default session config
- first-turn triage may update `agent_category`, `instruction_names`, and the session title before the main runtime loop begins
- session memory is the only implemented memory layer in the first code pass
- user-profile memory and long-term memory should stay scaffolded until their retrieval and write paths are implemented

## 8. Clear Boundary With The Separate UI

The UI is a separate product that talks to `aiix` through the protocol boundary. The backend should not assume anything about UI rendering or layout.

### UI Responsibilities

- render chat, history, backend activity, and logs
- manage UI-only interaction state
- send user intent as protocol messages
- provide explicit conversation `context` in `request.run.message`
- optionally provide `session_config` to create or update a session
- optionally persist UI-local recovery snapshots for its own restore flow

### Backend Responsibilities

- validate and accept or reject requests
- execute session and run logic
- call the LLM and tools
- assemble model-facing context through the agentic context engineering layer
- stream structured runtime events
- emit recovery metadata for session resume
- persist backend-owned memory, personality/profile, and backend session state
- keep runtime secrets behind a separate in-memory boundary
- resolve session config from default JSON plus any UI overrides
- inject backend-generated runtime environment heads-up context at session creation

### Important Boundary Rule

The backend should trust the UI as the sender of explicit chat context, but the backend must remain the authority for:

- run execution state
- tool calls
- model interactions
- backend memory
- backend recovery payloads
- backend secret handling

### Contract Alignment

`aiix` should follow the `cliui` message contract:

- one uniform envelope
- `request.*` from UI
- one first reply per request:
  - `signal.accepted`
  - or `signal.error`
- `signal.*` for runtime progress after acceptance

The backend should preserve:

- `request_id`
- `session_id`
- `turn_signature`
- ordered `sequence` when streaming

### 8.1 Tool Call Boundary

When the agent decides to call a function, the backend should inform the client before or as the tool starts.

Recommended control events:

- `signal.tool.call_requested`
  - emitted when the model returns a tool call
  - includes the agent-visible tool request payload
- `signal.tool.started`
  - emitted when execution actually begins
- `signal.tool.completed`
  - emitted when execution ends successfully
- `signal.tool.failed`
  - emitted when execution fails

Related session metadata event:

- `signal.session.updated`
  - emitted when backend-owned session metadata changes during runtime setup
  - used for first-turn triage updates such as title and selected agent category

Recommended fields for `signal.tool.call_requested`:

- tool `signature`
  - stable ID for this one tool call
- `tool_name`
  - requested tool name such as `shell_command`
- `arguments`
  - effective structured arguments after tool-owned defaults are applied; shell
    calls therefore persist `mode` and `working_directory` even when omitted by
    the model
- `requires_confirmation`
  - whether the backend is waiting for an explicit UI/user decision
- `confirmation_options`
  - optional choices such as `approve` or `reject`

Rule:

- nonempty assistant content accompanying a tool group is emitted once as
  `info.agent.message` before any tool-call lifecycle event in that group
- if `requires_confirmation` is false, the UI may display the event and the backend continues automatically
- if `requires_confirmation` is true, the backend must move the run into `waiting_instruction` and wait for the matching UI reply

Prototype rule:

- use a dedicated tool-call policy layer
- the current default policy allows all tool calls without confirmation
- later confirmation rules should be added by changing the policy implementation, not the runtime loop shape

### 8.2 Tool Confirmation Flow

Recommended client reply:

- `request.tool.confirm`

Recommended payload:

- tool `signature`
  - tool call being answered
- `decision`
  - user choice such as `approve` or `reject`
- `message`
  - optional user note or instruction for the runtime

Recommended behavior:

1. backend emits `signal.tool.call_requested`
2. if confirmation is required, backend emits `signal.run.status` with `waiting_instruction`
3. UI gathers user choice and sends `request.tool.confirm`
4. backend emits `signal.accepted` or `signal.error` for that confirmation request
5. backend resumes the run from the paused tool decision point

The CLI does not need to actively respond when the event is only informational. It only needs to reply when the event requires confirmation.

## 9. Runtime Flow

### 9.1 Message Run Flow

1. frontend sends a message for a session on the input plane
2. the orchestration dispatch loop validates and routes the request
3. session service resolves or creates the target session
4. session config is resolved from default config plus any request override
5. run service creates a new run
6. the orchestrator emits `signal.accepted`
7. if the session does not yet have a working agent category, the triage agent classifies the first message, updates the session title and instruction chain, and emits `signal.session.updated`
8. conversation service builds context from:
   - UI-supplied context
   - backend session state
   - retrieved memory
   - user profile
9. agent runtime reads the session config and calls the configured model provider
10. if the model requests a tool, backend emits `signal.tool.call_requested`
11. if the tool requires confirmation, backend emits `signal.run.status` with `waiting_instruction` and waits for `request.tool.confirm`
12. if the tool is allowed to continue, backend emits `signal.tool.started`
13. tool execution may stream stdout/stderr to the client through the stream plane
14. backend emits `signal.tool.completed` or `signal.tool.failed`
15. runtime continues the model/tool loop until there are no more tool calls
16. runtime streams assistant output and status events
17. recovery service updates durable session metadata
18. storage writes session, memory, and recovery updates

### 9.2 First-Turn Triage Flow

1. client sends the first user message for a new or unclassified session
2. backend resolves the fixed candidate agent profile list
3. triage agent selects the best-fit category
4. backend maps that category to the profile instruction chain
5. backend updates the session title and session config
6. backend emits `signal.session.updated`
7. backend reuses the same initial user message as the first message for the selected agent profile

### 9.3 Session Resume Flow

1. client sends `request.session.create_with_metadata`
2. backend validates the payload and emits `signal.accepted` or `signal.error`
3. recovery service reconstructs backend session state
4. session service marks the session as `resumed`
5. backend emits `signal.session.status`
6. backend emits `signal.session.recovery_updated` if recovery state changed

### 9.4 Stop Flow

1. frontend sends `request.run.stop` on the **emergency plane** (serviced ahead of
   queued input, even while the run is executing)
2. the orchestrator resolves the active run worker for the session
3. the orchestrator signals that run's `CancellationToken` and emits `signal.accepted`
4. the run worker notices the token at its next checkpoint and unwinds cooperatively,
   without stopping mid-write; any live shell subprocess is killed by its watchdog on
   the same token
5. runtime emits `signal.run.status` with `interrupted`; the orchestrator then emits
   `signal.session.updated` and `info.run.response` with `mode: "interrupted"` so the
   original `request.run.message` also has a terminal event
6. recovery state is updated only if durable state changed

### 9.6 Concurrent Instruction Flow

1. frontend sends `request.run.message` for a session that already has an active run
2. the orchestrator resolves the session-lifetime Agent Runtime
3. the orchestrator replies with `signal.accepted` and queues the message as a
   signed instruction
4. the runtime reports `signal.agent.instruction` with `queued`, then applies it
   at the next safe checkpoint between model/tool actions
5. `applied` is terminal for the instruction request; `rejected` is emitted if
   the turn ends before application

### 9.5 Tool Approval Flow

1. runtime receives a tool call from the model
2. backend emits `signal.tool.call_requested`
3. backend checks the tool confirmation policy
4. if confirmation is required:
   - backend emits `signal.run.status` with `waiting_instruction`
   - backend stores the pending tool interaction in backend state
   - backend waits for `request.tool.confirm`
5. if the tool is approved or does not need confirmation:
   - backend emits `signal.tool.started`
   - backend executes the tool
   - backend streams stdout/stderr if the tool supports streaming
   - backend emits `signal.tool.completed` or `signal.tool.failed`
6. runtime feeds the tool result back into the model loop

## 10. Data Model Frame

The following logical records are the simplest useful starting point for the architecture frame. Each field includes a brief comment so we can share the same meaning when implementation starts.

### Session

- `session_id` - stable ID for one topic/session.
- `title` - short human-readable name for the session.
- `status` - current session state such as `active`, `idle`, or `stopped`.
- `updated_at` - last time the session changed.
- `main_runtime_id` - the agent whose transcript is projected as the user-facing chat.
- `agents` - ID-keyed collection of all agents participating in the session.
- `command_tool_calls` - ordered durable history of interface-originated direct
  tool calls; these records are not agent transcript messages.
- `session_metadata` - shared UI/accounting metadata for the topic.
- `recovery_payload` - small backend-owned state used to restore the session later.
- `schema_version` - exact persisted schema version; only version 7 is accepted.

### Agent

- `runtime_id` - stable ID unique inside the session.
- `agent_type` - runtime/profile role such as `main` or `coding_engineer`.
- `parent_runtime_id` - delegating agent, or `null` for the main agent.
- `task_name` - the model-supplied delegated task name, when applicable.
- `workspace`, `model`, and `appended_message` - independently customizable
  first-class runtime properties; `adapter_type` and `credential_name` are
  first-class persisted snapshots derived from the current model catalog.
- `config` - behavioral settings only (prompt chain, memory flags, iteration limit);
  first-class properties are not duplicated here.
- `metadata` - agent-scoped usage and compact conversation outcome summaries.
- `messages` - this agent's isolated model transcript.

Active turn lifecycle is owned solely by the agent's session-lifetime
`RuntimeObject`. It is not duplicated in the session record. The latest terminal
conversation outcome may be summarized under agent metadata for catalog and
resume rendering, but it is not an operational authority.

### Command Tool Call

- `command_call_id` - stable ID for one `/core.tool_call.<tool_name>` execution.
- `source_runtime_id` - session agent runtime whose workspace/config provide execution context;
  direct-call authorization comes from the complete core execution registry.
- `tool_name`, `arguments` - resolved tool invocation.
- `status` - `running`, `completed`, `failed`, or recovery-marked `interrupted`.
- `requested_at`, `completed_at` - durable lifecycle timestamps.
- `result` - normalized `ToolResult`, or `null` while running.
- `spawned_runtime_ids` - agents created by the tool, including direct
  `call_subagent` results.

Command tool-call records are session operational history. They do not become
messages for the invoking agent and are excluded from that agent's
`CanonicalInferenceContext`. Agents created by a command are ordinary nested
agents and therefore retain their own messages and canonical contexts.

### Message

- `sys.info_id` - stable information ID for one message.
- `sys.parent_id` - optional semantic parent information ID; tool results use
  the corresponding tool call's information ID.
- `role` - sender type such as `user`, `assistant`, `tool`, or `system`.
- `content` - plain text message content.
- `created_at` - time the message was created.
- `tool_calls` - optional structured tool requests on an assistant message;
  each call has its own `sys.info_id` and `sys.parent_id`.
- `name` - optional tool name on a tool-result message.

Persistence rule:

- save each complete assistant tool-request turn and all of its tool-result
  messages as one ordered batch
- these messages are durable model context but are not rendered as additional
  frontend chat messages
- a delegated subagent's compact result is stored in the major session as the
  `call_subagent` tool result, including its model-supplied `task_name`,
  nested runtime ID, human-readable delegation record, and agent
  `critical_steps` and `result`
- the subagent's detailed tool turns stay in its own agent transcript within the
  same session

Canonical filesystem shape (abbreviated):

```json
{
  "schema_version": 7,
  "session_id": "sess_123",
  "title": "Implement caching",
  "status": "idle",
  "updated_at": "2026-08-08T12:00:00Z",
  "main_runtime_id": "runtime_agent_123",
  "tool_runtime_id": "runtime_tool_123",
  "runtime_ids": ["runtime_agent_123", "runtime_tool_123"],
  "agents": {
    "runtime_agent_123": {
      "runtime_id": "runtime_agent_123",
      "agent_type": "main",
      "parent_runtime_id": null,
      "task_name": null,
      "workspace": "C:\\work\\repo",
      "model": "claude-sonnet-4-6",
      "adapter_type": "anthropic",
      "credential_name": "claude_api_key",
      "appended_message": null,
      "config": {"instruction_names": ["core_identity", "reasoning_loop"]},
      "metadata": {},
      "messages": []
    }
  },
  "command_tool_calls": [],
  "session_metadata": {},
  "recovery_payload": {}
}
```

Older session schemas are deliberately neither loaded nor migrated.

### User Profile

- `user_id` - stable ID for the local user.
- `preferences` - saved defaults such as tone, language, or response style.
- `updated_at` - last time the profile was updated.

Note:

- secrets such as API keys are not part of the user profile record

### Memory Record

- `memory_id` - stable ID for one memory entry.
- `scope` - where the memory applies: `user` or `session`.
- `session_id` - target session when the scope is `session`.
- `content` - the actual remembered fact or note.
- `updated_at` - last time the memory was created or revised.

### Tool Definition

- `tool_name` - stable name used by the agent to call the tool.
- `description` - short explanation of what the tool does.
- `input_schema` - input shape the tool accepts.

## 11. Local Storage Design

For the prototype, persistence should be simple, durable, and modular.

### Storage Module Rule

Storage should be added to the project as a dedicated module behind interfaces. The rest of the backend should depend on storage contracts, not directly on SQLite or any other database engine.

This makes it easier to switch between:

- filesystem storage for the first prototype
- SQLite later if needed
- another SQL database later
- another storage system if product needs change

### Recommended Storage Shape

Use one storage module with:

- `StorageProvider`
  - top-level backend storage entry point; its root is the orchestrator's workspace
- `SessionRepository`
  - read and write session records. A session record is **self-contained**: it
    carries an ID-keyed agent collection, and each agent carries its own
    conversation context and run history. One session file is everything needed
    to restore the complete agent tree; there are no separate agent, message, or
    run repositories.
- `ProfileRepository`
  - read and write user profile records (cross-session)
- `MemoryRepository`
  - read and write memory records (cross-session)
- `ArtifactStore`
  - store larger files when needed

### Interface Rule

Application services should talk only to repository interfaces. Concrete database code should stay inside storage adapters.

Suggested flow:

- application layer depends on storage interfaces
- storage module provides concrete adapters
- runtime configuration selects which adapter to load

### Default Prototype Implementation

Recommended first implementation:

- `FilesystemStorageProvider` for structured prototype state
- local filesystem-backed artifact handling for larger generated files, logs, or cached outputs

Filesystem should be the default prototype adapter, not the only supported design.

### Storage Domains

The storage root is the orchestrator's **workspace** folder, established once at
startup by `request.workspace.init` (see
[event-communication-contract.md](event-communication-contract.md) §6.0):

```text
<workspace>/
  config.json   # integrated config; written by the frontend before init, read by the backend
  temp/         # scratch files and scripts
  sessions/     # session_store — one self-contained file per session
  profiles/     # profile_store — user personality and preference records
  memories/     # memory_store — retrievable memory entries
```

`config.json` is prepared by the frontend **before** it starts the backend: it
combines the backend's own default `core` section (from
`aiix.orchestration.workspace.default_core_config()`, the tool the backend provides)
with its own `cli` / `secrets` sections (from `aiix_interface/default_config.json`)
and writes the whole file. On `request.workspace.init` the orchestrator creates its
runtime subfolders and only *reads* `core`. The write is skipped when `config.json`
already exists, so user edits survive a restart.

- `session_store`
  - session metadata, config, recovery payload, and **conversation context**
- `profile_store`
  - user personality and preference records (cross-session)
- `memory_store`
  - retrievable memory entries (cross-session)

Messages live inside their session record because they are the durable model and
frontend context needed to restore that session. Runtime lifecycle records live
separately under `runtimes/`.

### Adapter Examples

Possible adapters later:

- `FilesystemStorageProvider`
- `SQLiteStorageProvider`
- `PostgresStorageProvider`
- `FileStorageProvider` for simple prototypes or tests
- `InMemoryStorageProvider` for tests and mock runtime

### Design Constraints

- repository interfaces should use backend domain models, not SQL-specific types
- query behavior should stay simple in v1
- schema validation should stay inside the concrete storage adapter
- switching storage should not require changes in session, run, memory, or protocol services

### Persistence Rules

- persist sessions independently from UI state
- persist user profile and long-term memory as backend-owned data
- avoid persisting every transient streaming chunk
- persist only milestone state needed for recovery, audit, and memory
- never persist raw API keys or other secrets in normal storage records

### 11.1 Secret Handling Design

The backend should use a separate secret module for provider credentials such as
OpenAI and Anthropic API keys.

Recommended module shape:

- `SecretStore`
  - top-level interface for setting, reading, masking, and clearing secrets
- `InMemorySecretStore`
  - default prototype implementation

Suggested behavior:

- secrets are stored only in process memory
- secrets are keyed by logical name, not by file path
- callers ask the secret store for a secret only at the point of use
- logs and emitted protocol events must never include the raw secret value
- application storage modules must never depend on the secret store for persistence

Prototype flow:

1. UI or CLI provides an API key to the backend
2. backend stores it in `InMemorySecretStore`
3. model gateway reads it when calling the selected provider
4. backend returns only masked status if the client asks whether a key is set
5. backend forgets the key when cleared or when the process exits

This design keeps secrets available during runtime while keeping them separate from sessions, filesystem storage, and normal protocol payloads.

### 11.2 Default Session Config File

The backend should ship one default session config JSON file inside the project.

Prototype rule:

- this file is the source of default provider/model/runtime settings
- session creation loads from this file first
- UI-provided `session_config` values override only the fields they specify
- raw secrets from UI input are stripped before the merged config is persisted

This keeps the UI simple while still letting users customize provider/model behavior per session.

## 12. Session And Topic Management

The system should treat sessions as the topic boundary.

Requirements:

- users can create multiple sessions
- one session-lifetime main agent runtime and one Standby Tool Runtime per session
- one active agent turn state machine per session; later user messages become
  instructions for it
- session switching should not mix memory or pending execution state across topics
- long-term user profile may be shared across sessions
- session memory should remain scoped unless explicitly promoted into long-term memory

Recommended rule:

- use session-local memory by default
- promote facts into long-term memory only through explicit backend logic

## 13. Transport Design

The orchestration layer talks through one conduit, `EventBus`, and does not know
whether a frontend is in-process or bridged over a wire.

The conduit:

- `EventBus`
  - the single seam every message crosses, in both directions
  - the orchestration layer reads inbound requests from it and emits replies onto it;
    it does not know the frontend's presentation or wire format (see §6.2.1)

Today the CLI frontend and the orchestration layer run in one process and share the
conduit directly (contract messages are typed `Event` objects). A separate-process
client connects by serializing those events through a transport bridge. This keeps
the design compatible with:

- the in-process CLI and TUI (today)
- a separate UI process, over a transport bridge
- mock frontend testing

### 13.1 Frontend Language Protocol

The language protocol is an optional frontend-local unit above the backend
EventContract. It centralizes input parsing, dotted command dispatch, terminal
execution, and command confirmation for frontends that adopt it. The repository's
CLI and TUI wrappers do so; other clients may implement the EventContract
directly.

`InterfaceProtocol.handle_input()` returns an `InterfaceResponse`. When a local
command needs approval, the response carries `directive: "confirm"` plus an opaque,
one-time continuation ID and safe display metadata. The protocol keeps the
deferred operation in memory; the frontend calls
`resolve_confirmation(id, accepted)`. Sensitive values must never enter the
response or renderer queue.

The ID is retained even though a simple CLI could assume one pending prompt. It
prevents asynchronous or multi-modal frontends from applying a decision to the
wrong operation and lets stale/double resolutions fail explicitly. This local
continuation is separate from backend `request.tool.confirm`, which resumes a
paused agent tool call through the EventContract.

The canonical design, API, extension rules, and frontend examples are in
[interface-protocol.md](interface-protocol.md).

### 13.2 Three-Plane Conduit Model

`EventBus` is split into three logical planes:

- `Input Plane`
  - normal inbound requests: frontend user turns and the runtime's own
    `request.tool.exec`
- `Emergency Plane`
  - highest-priority inbound control (`request.run.stop`), drained ahead of the input
    plane on every dispatch tick so interrupts preempt queued messages
- `Output Plane`
  - all outbound messages: `signal.*` and stream chunks, drained by the
    frontend's single renderer

Control envelopes (`request.*`, `signal.*`) and stream chunks (tool
stdout/stderr) travel on these planes without being forced into one shape: streams
carry their own headers so they are not wrapped in heavy JSON.

### 13.3 A Wire Bridge For a Separate UI

A separate-process UI is not wired today. When one is added, its transport bridge
maps the conduit onto a wire — reading inbound envelopes onto the input/emergency
planes and writing the output plane back out. A framed, LSP-like format is a natural
fit: replace newline-delimited JSON with a framed message format:

- headers
  - `Content-Type`
  - `Content-Length`
  - optional stream metadata headers
- body
  - either JSON for control messages
  - or raw text/bytes for stream chunks

Recommended content types:

- `application/json`
  - control plane messages
- `text/plain`
  - stdout/stderr text chunks
- `application/octet-stream`
  - future binary stream payloads if needed

### 13.4 Stream Metadata

Recommended metadata for one stream chunk:

- `stream_id`
  - stable ID for the stdout/stderr stream
- tool `signature`
  - owning tool call
- `channel`
  - `stdout` or `stderr`
- `sequence`
  - chunk order for reconstruction

Recommended stream lifecycle:

1. backend emits `signal.tool.started` with `stream_id`
2. backend sends stream chunks on the stream plane
3. backend emits `signal.tool.completed` or `signal.tool.failed`

### 13.5 Example Framed Transport

Control message frame:

```text
Content-Type: application/json
Content-Length: 178

{"type":"signal.tool.started","request_id":"req_1","turn_signature":"sig_turn_1","data":{"signature":"sig_tool_1","tool_name":"shell_command","stream_id":"stream_1"}}
```

Stream chunk frame:

```text
Content-Type: text/plain
X-Stream-Id: stream_1
X-Tool-Call-Id: tool_1
X-Channel: stdout
X-Sequence: 1
Content-Length: 24

installing dependencies...
```

Completion stays on the control plane:

```text
Content-Type: application/json
Content-Length: 173

{"type":"signal.tool.completed","request_id":"req_1","turn_signature":"sig_turn_1","data":{"signature":"sig_tool_1","stream_id":"stream_1","exit_code":0}}
```

### 13.6 Why This Is Preferred

This design is recommended because it:

- keeps request/status messages small and readable
- avoids wrapping every stdout/stderr chunk in heavy JSON
- makes stdout and stderr explicit
- preserves chunk order with sequence numbers
- can later map cleanly onto WebSocket or HTTP streaming transports

## 14. Repository Shape

The current layout. The backend package (`aiix`) hosts the orchestration layer and
the runtime; `aiix_interface` is an optional frontend-side toolkit; and both
`aiix_cli` and `aiix_tui` are wrappers built on it. Each frontend is its own
top-level package, so the backend package holds no frontend code.

```text
aiix/
  docs/
    spec.md
  scripts/            # smoke tests + in-process harness
  src/
    aiix/
      orchestration/  # orchestrator.py, event_bus.py (EventBus), event_sink.py,
                      # session_service.py, workspace.py
      runtime/        # agent.py, tool_gateway.py, tool_registry.py, tool_policy.py,
                      # shell_tool.py, delegate_tool.py, subagent.py, triage.py,
                      # model_gateway.py, agentic_context_engineering.py, memory.py,
                      # cancellation.py
      config/         # session config, prompt collection, agent/subagent profiles
      domain/         # protocol.py (envelope + builders), models.py
      security/       # secret_store.py
      storage/        # base.py, filesystem.py (storage provider + repositories)
      bootstrap.py    # build_application / build_orchestrator wiring
    aiix_interface/   # protocol.py, gateway_client.py, commands.py, config.py, secrets.py
    aiix_cli/         # CLI frontend: app.py (session loop + main), renderer.py
    aiix_tui/         # Textual wrapper over aiix_interface + EventBus
```

## 15. V1 Implementation Priorities

The first backend milestone should focus on a narrow but complete vertical slice.

### V1 Must Have

- gateway contract implementing the `cliui` request/signal/info lifecycle over `EventBus`
- session creation and switching
- single-run message execution per session
- model gateway routing for OpenAI and Anthropic
- tool registry for a small starter function set, executed through tool inversion
- local session/message storage
- local user profile and memory storage
- CLI frontend over the in-process orchestration layer

### V1 Can Wait

- advanced memory ranking
- distributed execution
- rich permission policies
- cloud sync
- multimodal content handling beyond text-first flows

## 16. Open Questions For Later Design Passes

- exact transport choice for the first real UI integration
- exact recovery payload schema owned by the backend
- rules for when session memory is promoted to long-term memory
- how much run trace data should be persisted locally
- whether the backend or UI is the long-term source of truth for full chat history in production
- whether tool execution needs a dedicated sandbox manager in v1 or a later phase

## 17. Summary

The architecture for `aiix` is:

- one orchestration layer that hosts the runtime and owns the services
- one `EventBus` gateway conduit (input, emergency, output) between every frontend
  and the orchestration layer
- one thin CLI wrapper composed with the optional interface-protocol toolkit,
  in-process with the orchestration layer
- one session-centered agent runtime, with tools executed through inversion
- one model gateway for external LLM APIs
- one tool/function layer for agent actions
- one local persistence layer for sessions, memory, and user personality/profile

This gives us a stable frame for implementation while keeping room to refine the wire
bridge for a separate UI, storage details, and deeper agent behavior later.
