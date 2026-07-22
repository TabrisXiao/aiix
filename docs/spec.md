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
- backend protocol handling for external clients
- CLI interface built on the same backend core
- local persistence for backend state

### Out Of Scope For `aiix`

- UI rendering, layout, and visual interaction design
- UI-only state such as panel layout, drafts, and local presentation behavior
- transport-specific logic leaking into core agent code
- direct embedding of business logic into the CLI shell

## 4. Architecture Principles

### One Core, Multiple Clients

The UI and CLI should both use the same application core. They should differ only in how they send user intents in and render events out.

### Protocol First

The UI/backend boundary should follow one message envelope and one request/signal/event lifecycle so `cliui`, mock clients, and the real backend remain compatible.

### Session-Centric Execution

Every user conversation belongs to a session. A session may contain multiple runs. Session state should be resumable and isolated from other sessions.

### Memory Is Layered

Short-lived run context, session conversation state, and long-term user memory should be separate concerns with different storage and retrieval rules.

### Storage Is Local By Default

Local persistence should be the default for backend state in the prototype. Cloud sync can be added later behind storage interfaces.

## 5. System Context

```mermaid
flowchart LR
    UI["Separate UI Client<br/>cliui or future app"] --> PG["Protocol Gateway"]
    CLI["CLI Client"] --> CC["CLI Command Layer"]
    PG --> APP["Application Core"]
    CC --> APP
    APP --> AGENT["Agent Runtime"]
    APP --> SESS["Session Service"]
    APP --> MEM["Memory Service"]
    APP --> TOOL["Tool Registry / Executor"]
    APP --> MODEL["Model Gateway"]
    SESS --> STORE["Local Storage"]
    MEM --> STORE
    TOOL --> EXT["Local / External Functions"]
    MODEL --> LLM["LLM Provider APIs"]
```

### 5.1 Architecture Layout Diagram

The diagram below shows the internal layout more explicitly, including the client boundary, shared application core, agent runtime, and pluggable storage module.

```mermaid
flowchart TB
    subgraph CLIENTS["Clients"]
        UI["Separate UI"]
        CLI["CLI"]
    end

    subgraph BOUNDARY["Boundary Layer"]
        PG["Protocol Gateway"]
        CL["CLI Command Layer"]
    end

    subgraph APP["Application Core"]
        SS["Session Service"]
        RS["Run Service"]
        CS["Conversation Service"]
        IS["Interaction Service"]
        RCS["Recovery Service"]
        EB["Event Bus"]
    end

    subgraph RUNTIME["Agent Runtime"]
        TA["Triage Agent"]
        ORCH["Planner / Orchestrator"]
        ACE["Agentic Context Engineering"]
        MG["Model Gateway"]
        MR["Memory Retrieval"]
        TR["Tool Registry"]
        TE["Tool Executor"]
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

    UI --> PG
    CLI --> CL

    PG --> SS
    PG --> RS
    PG --> EB
    CL --> SS
    CL --> RS
    CL --> EB

    SS --> CS
    SS --> RCS
    RS --> TA
    RS --> ORCH
    CS --> ORCH
    IS --> EB
    RCS --> EB

    TA --> MG
    TA --> ACE
    ORCH --> ACE
    ACE --> MG
    ACE --> MR
    ORCH --> TR
    TR --> TE
    TE --> TOOLS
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

    EB --> PG
    EB --> CL
```

### 5.2 Reading The Diagram

- clients enter through either the UI protocol or the CLI layer
- both client paths use the same application core
- the application core delegates reasoning work to the agent runtime
- the runtime talks to LLM APIs and tools, but not directly to client code
- all persistence goes through the storage module and its repository contracts
- the storage provider selects concrete adapters such as filesystem, SQLite, or another backend later
- runtime and application events return through the event bus to the active client

## 6. High-Level Module Design

The recommended shape is a layered backend with a thin boundary layer and a shared core.

### 6.1 Client Boundary Layer

This layer accepts input from clients and translates it into internal application commands.

Modules:

- `Protocol Gateway`
  - handles backend messages from external UI clients
  - validates the shared message envelope
  - preserves `request_id`, `session_id`, and `run_id`
  - emits `signal.*` and `event.*` messages according to the `cliui` contract
- `CLI Command Layer`
  - provides a terminal-first way to create sessions, send messages, stop runs, and inspect state
  - should call the same internal services as the protocol gateway
  - should not contain separate agent logic

### 6.2 Application Core

This layer owns use cases and orchestration.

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
- `Event Bus`
  - publish structured runtime events from the core to any client adapter
- `Application Core` (the always-on communication center)
  - the module that binds the services above into one live loop
  - hosts the agent runtime and mediates every message between clients and runtime
  - always listening: services fast requests inline and offloads each run onto a
    worker thread, so it never blocks on an in-flight run
  - see §6.2.1 for the concurrency model this enables

### 6.2.1 Always-On Application Core

The application core is the **communication center** between the client and the
agent runtime. It hosts the runtime and is responsible for staying responsive at
all times: it can receive input at any moment and take the required action, even
while a previous run is still executing.

This is a deliberate change from the first prototype, where the transport read
loop ran each request to completion inline. A `request.run.message` blocked that
loop for the whole run, so nothing else — not an interrupt, not a status check,
not a second message — could be serviced until the run finished. The core now
realizes the shape this document always described (an Interaction Service plus an
Event Bus): orchestration lives in the core, and the transport is a thin adapter.

Responsibilities:

- accept already-parsed protocol requests through one `handle()` entry point
- push protocol messages back through an injected `OutputChannel`, so the core
  stays transport-agnostic (stdio today, another transport later)
- dispatch each request to the right service or to the runtime
- own run concurrency and interruption

Concurrency model:

- **One reader, many workers.** The transport calls `handle()` sequentially on a
  single reader thread; `handle()` must return quickly. Fast requests (status,
  secrets, session create/stop, interrupt) are serviced inline. A
  `request.run.message` is validated, accepted, and then handed to a dedicated
  worker thread that runs the model/tool loop.
- **One active run per session.** This preserves the run-service rule. A second
  `request.run.message` for a busy session receives `signal.busy` (not an error
  and not a queue); the active run is untouched.
- **Interrupt while running.** `request.run.stop` signals the run's
  `CancellationToken`. Because stop is handled on the reader thread, it lands
  while the run is still executing. The runtime checks the token at safe
  checkpoints between steps (never mid-write) and unwinds to `interrupted`.
- **Parallel independent services.** Requests that do not touch a busy session's
  run are answered immediately, in parallel with the active run.
- **Serialized output.** The `OutputChannel` implementation serializes writes, so
  frames emitted by the reader thread and by run workers never interleave.

```mermaid
flowchart TB
    subgraph CORE["Application Core (always listening)"]
        H["handle(request) - reader thread"]
        RC["Run controller<br/>session_id -> cancel token + worker"]
        OUT["OutputChannel (serialized writes)"]
    end
    RD["Transport reader"] --> H
    H -->|"status / secret / session / stop"| OUT
    H -->|"run.message (not busy)"| W["Run worker thread<br/>AgentRuntime loop"]
    H -->|"run.message (busy)"| OUT
    H -->|"run.stop -> cancel()"| RC
    RC -.->|"CancellationToken"| W
    W --> OUT
    OUT --> WR["Transport writer"]
```

Cooperative cancellation:

- interruption is cooperative, not a forced kill, so backend state stays
  consistent: the runtime polls a `CancellationToken` between iterations, after
  each model call, and before each tool call
- the same token is threaded into delegated subagent runs, so stopping the major
  run also unwinds in-flight subagent work at its next checkpoint

### 6.3 Agent Runtime Layer

This layer performs actual agent work.

Modules:

- `Planner / Orchestrator`
  - decides the next step in a run
  - calls the model
  - decides whether to answer directly, call a function, or request user interaction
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
- `Tool Call Policy`
  - decides whether a requested tool call needs confirmation before execution
  - keeps approval rules separate from transport and tool implementation
- `Tool Executor`
  - executes backend functions and returns normalized results to the runtime
  - emits tool lifecycle events and exposes stdout/stderr stream handles when supported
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

### 7.1 Protocol Gateway

The protocol gateway is the backend-facing implementation of the contract described in the `cliui` docs.

Responsibilities:

- accept `request.*` messages
- return exactly one first response:
  - `signal.accepted`
  - or `signal.error`
- stream follow-up `event.*` messages only after acceptance
- keep request correlation stable
- remain transport-agnostic internally

The gateway should support at least:

- `request.backend.status_check`
- `request.run.message`
- `request.run.stop`
- `request.tool.confirm`
- `request.session.create`
- `request.session.create_with_metadata`
- `request.session.stop`

### 7.2 CLI Command Layer

The CLI should be a thin shell over the same application services used by the UI protocol.

Suggested CLI responsibilities:

- create or list sessions
- switch active session
- send a user message
- stream assistant output in terminal form
- show tool call progress and stream tool output
- stop an active run
- inspect basic backend status

The CLI should not bypass session, memory, or recovery logic.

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

This keeps the system open to different LLM vendors without changing session or tool orchestration.

### 7.8 Secret Store

Secrets such as API keys should live behind a dedicated in-memory module, not inside the normal storage layer.

Responsibilities:

- keep secrets available during the current backend process lifetime
- provide secrets to modules such as the model gateway when needed
- avoid writing raw secret values to filesystem storage, logs, or protocol events
- support later replacement with OS-backed secure storage without changing application services

Recommended rules:

- keep secrets in memory only for the prototype
- identify secrets by stable keys such as `openai_api_key`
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

- `provider`
  - backend provider name such as `openai`
- `model`
  - model identifier for that provider
- `secret_name`
  - logical secret key used by the secret store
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
- `event.*` for runtime progress after acceptance

The backend should preserve:

- `request_id`
- `session_id`
- `run_id`
- ordered `sequence` when streaming

### 8.1 Tool Call Boundary

When the agent decides to call a function, the backend should inform the client before or as the tool starts.

Recommended control events:

- `event.tool.call_requested`
  - emitted when the model returns a tool call
  - includes the agent-visible tool request payload
- `event.tool.started`
  - emitted when execution actually begins
- `event.tool.completed`
  - emitted when execution ends successfully
- `event.tool.failed`
  - emitted when execution fails

Related session metadata event:

- `event.session.updated`
  - emitted when backend-owned session metadata changes during runtime setup
  - used for first-turn triage updates such as title and selected agent category

Recommended fields for `event.tool.call_requested`:

- `tool_call_id`
  - stable ID for this one tool call
- `tool_name`
  - requested tool name such as `shell_command`
- `arguments`
  - structured arguments returned by the model for the tool call
- `agent_message`
  - optional assistant-side explanatory text that came with the tool call
- `requires_confirmation`
  - whether the backend is waiting for an explicit UI/user decision
- `confirmation_options`
  - optional choices such as `approve` or `reject`

Rule:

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

- `tool_call_id`
  - tool call being answered
- `decision`
  - user choice such as `approve` or `reject`
- `message`
  - optional user note or instruction for the runtime

Recommended behavior:

1. backend emits `event.tool.call_requested`
2. if confirmation is required, backend emits `event.run.status` with `waiting_instruction`
3. UI gathers user choice and sends `request.tool.confirm`
4. backend emits `signal.accepted` or `signal.error` for that confirmation request
5. backend resumes the run from the paused tool decision point

The CLI does not need to actively respond when the event is only informational. It only needs to reply when the event requires confirmation.

## 9. Runtime Flow

### 9.1 Message Run Flow

1. client sends a message for a session
2. boundary layer validates and routes the request
3. session service resolves or creates the target session
4. session config is resolved from default config plus any request override
5. run service creates a new run
6. protocol gateway emits `signal.accepted`
7. if the session does not yet have a working agent category, the triage agent classifies the first message, updates the session title and instruction chain, and emits `event.session.updated`
8. conversation service builds context from:
   - UI-supplied context
   - backend session state
   - retrieved memory
   - user profile
9. agent runtime reads the session config and calls the configured model provider
10. if the model requests a tool, backend emits `event.tool.call_requested`
11. if the tool requires confirmation, backend emits `event.run.status` with `waiting_instruction` and waits for `request.tool.confirm`
12. if the tool is allowed to continue, backend emits `event.tool.started`
13. tool execution may stream stdout/stderr to the client through the stream plane
14. backend emits `event.tool.completed` or `event.tool.failed`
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
6. backend emits `event.session.updated`
7. backend reuses the same initial user message as the first message for the selected agent profile

### 9.3 Session Resume Flow

1. client sends `request.session.create_with_metadata`
2. backend validates the payload and emits `signal.accepted` or `signal.error`
3. recovery service reconstructs backend session state
4. session service marks the session as `resumed`
5. backend emits `event.session.status`
6. backend emits `event.session.recovery_updated` if recovery state changed

### 9.4 Stop Flow

1. client sends `request.run.stop` (accepted even while the run is executing)
2. core resolves the active run worker for the session
3. core signals that run's `CancellationToken` and emits `signal.accepted`
4. the run worker notices the token at its next checkpoint and unwinds
   cooperatively, without stopping mid-write
5. runtime emits `event.run.status` with `interrupted`; the core then emits
   `event.session.updated` and `event.run.response` with `mode: "interrupted"` so
   the original `request.run.message` also has a terminal event
6. backend updates recovery state only if durable state changed

### 9.6 Busy Flow

1. client sends `request.run.message` for a session that already has an active run
2. core detects the live run worker for that session
3. core replies with `signal.busy` (including the `active_run_id` when known)
4. the active run is untouched and keeps streaming its own events
5. the client may resend after the run completes, or send `request.run.stop` to
   interrupt the active run first

### 9.5 Tool Approval Flow

1. runtime receives a tool call from the model
2. backend emits `event.tool.call_requested`
3. backend checks the tool confirmation policy
4. if confirmation is required:
   - backend emits `event.run.status` with `waiting_instruction`
   - backend stores the pending tool interaction in backend state
   - backend waits for `request.tool.confirm`
5. if the tool is approved or does not need confirmation:
   - backend emits `event.tool.started`
   - backend executes the tool
   - backend streams stdout/stderr if the tool supports streaming
   - backend emits `event.tool.completed` or `event.tool.failed`
6. runtime feeds the tool result back into the model loop

## 10. Data Model Frame

The following logical records are the simplest useful starting point for the architecture frame. Each field includes a brief comment so we can share the same meaning when implementation starts.

### Session

- `session_id` - stable ID for one topic/session.
- `title` - short human-readable name for the session.
- `status` - current session state such as `active`, `idle`, or `stopped`.
- `updated_at` - last time the session changed.
- `session_config` - persisted safe config used by the runtime for this session.
- `recovery_payload` - small backend-owned state used to restore the session later.

### Run

- `run_id` - stable ID for one execution inside a session.
- `session_id` - the parent session for this run.
- `status` - current run state such as `running`, `completed`, or `failed`.
- `started_at` - time the run began.
- `finished_at` - time the run ended, if it has ended.

### Message

- `message_id` - stable ID for one chat message.
- `session_id` - the session this message belongs to.
- `role` - sender type such as `user`, `assistant`, or `system`.
- `content` - plain text message content.
- `created_at` - time the message was created.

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
  - top-level backend storage entry point
- `SessionRepository`
  - read and write session records
- `RunRepository`
  - read and write run records
- `MessageRepository`
  - read and write message records
- `ProfileRepository`
  - read and write user profile records
- `MemoryRepository`
  - read and write memory records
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

- `session_store`
  - session metadata and recovery payloads
- `message_store`
  - persisted user and final assistant messages
- `run_store`
  - run state and traces
- `profile_store`
  - user personality and preference records
- `memory_store`
  - retrievable memory entries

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
- migration logic should stay inside the concrete storage adapter
- switching storage should not require changes in session, run, memory, or protocol services

### Persistence Rules

- persist sessions independently from UI state
- persist user profile and long-term memory as backend-owned data
- avoid persisting every transient streaming chunk
- persist only milestone state needed for recovery, audit, and memory
- never persist raw API keys or other secrets in normal storage records

### 11.1 Secret Handling Design

The backend should use a separate secret module for credentials such as the OpenAI API key.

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
3. model gateway reads it when calling OpenAI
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
- one active run at a time per session in v1
- session switching should not mix memory or pending execution state across topics
- long-term user profile may be shared across sessions
- session memory should remain scoped unless explicitly promoted into long-term memory

Recommended rule:

- use session-local memory by default
- promote facts into long-term memory only through explicit backend logic

## 13. Transport Design

The backend core should not depend on a single transport.

Recommended boundary:

- `ClientTransportAdapter`
  - receives protocol messages
  - emits protocol messages
- `Protocol Gateway`
  - understands message semantics
- `Application Core`
  - does not know whether the client is connected by stdio, local socket, WebSocket, or in-process CLI
  - receives already-parsed requests through `handle()` and emits replies through
    an injected `OutputChannel`; a transport adapter implements that channel over
    its wire format (see §6.2.1)

For prototype work, this keeps the backend compatible with:

- separate UI process
- mock UI testing
- CLI shell

### 13.1 Two-Plane Transport Model

The transport should be split into two logical planes:

- `Control Plane`
  - carries normal protocol envelopes such as `request.*`, `signal.*`, and `event.*`
  - used for session state, run state, tool metadata, confirmations, and final responses
- `Stream Plane`
  - carries streaming payloads such as tool stdout and stderr
  - should not be forced into the normal line-delimited JSON event shape

This keeps the request lifecycle readable while letting stream data move efficiently.

### 13.2 Recommended Streaming Direction

Recommended rule:

- keep JSON envelopes for control messages
- use framed transport messages for stream payloads

For `stdio`, the recommended next step is to replace pure newline-delimited JSON with a framed message format similar to LSP:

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

### 13.3 Stream Metadata

Recommended metadata for one stream chunk:

- `stream_id`
  - stable ID for the stdout/stderr stream
- `tool_call_id`
  - owning tool call
- `channel`
  - `stdout` or `stderr`
- `sequence`
  - chunk order for reconstruction

Recommended stream lifecycle:

1. backend emits `event.tool.started` with `stream_id`
2. backend sends stream chunks on the stream plane
3. backend emits `event.tool.completed` or `event.tool.failed`

### 13.4 Example Framed Transport

Control message frame:

```text
Content-Type: application/json
Content-Length: 178

{"type":"event.tool.started","request_id":"req_1","run_id":"run_1","data":{"tool_call_id":"tool_1","tool_name":"shell_command","stream_id":"stream_1"}}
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

{"type":"event.tool.completed","request_id":"req_1","run_id":"run_1","data":{"tool_call_id":"tool_1","stream_id":"stream_1","exit_code":0}}
```

### 13.5 Why This Is Preferred

This design is recommended because it:

- keeps request/status messages small and readable
- avoids wrapping every stdout/stderr chunk in heavy JSON
- makes stdout and stderr explicit
- preserves chunk order with sequence numbers
- can later map cleanly onto WebSocket or HTTP streaming transports

## 14. Suggested Repository Shape

This is a planning shape, not a locked final layout.

```text
aiix/
  docs/
    spec.md
  src/
    boundary/
      protocol/
      cli/
    application/
      sessions/
      runs/
      conversations/
      recovery/
      interactions/
    runtime/
      agent/
      model/
      tools/
      memory/
    security/
      secret_store.py
    infrastructure/
      storage/
        contracts/
        adapters/
          sqlite/
          memory/
          filesystem/
      transport/
      providers/
      logging/
    domain/
      entities/
      value_objects/
      contracts/
```

## 15. V1 Implementation Priorities

The first backend milestone should focus on a narrow but complete vertical slice.

### V1 Must Have

- protocol gateway implementing the `cliui` request/signal/event contract
- session creation and switching
- single-run message execution per session
- model gateway for one LLM provider
- tool registry for a small starter function set
- local session/message storage
- local user profile and memory storage
- CLI shell using the same application core

### V1 Can Wait

- multi-provider model routing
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

The proposed architecture for `aiix` is:

- one shared backend core
- one protocol boundary for separate UIs
- one thin CLI shell for local use
- one session-centered agent runtime
- one model gateway for external LLM APIs
- one tool/function layer for agent actions
- one local persistence layer for sessions, memory, and user personality/profile

This gives us a stable frame for implementation while keeping room to refine transport, storage details, and deeper agent behavior later.
