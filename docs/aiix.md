# AIIX Architecture

This document describes the architecture implemented by the current source tree. It
is derived from the code in `src/` and the executable regression scripts in
`scripts/`; older design documents are not treated as authoritative here. Shared
terminology is defined in `docs/glossary.md`.

## 1. System shape

AIIX is a local, backend-first agent assistant for Python 3.11+. The CLI and Textual
TUI are thin frontends over the same in-process backend. The backend owns sessions,
agent execution, model routing, tools, runtime lifecycle, persistence, recovery, and
resource admission.

The implementation has four top-level packages:

| Package | Responsibility |
| --- | --- |
| `aiix` | Domain records, orchestration, runtime execution, providers, tools, storage, configuration, and application composition |
| `aiix_interface` | Shared frontend input language, commands, gateway client, request correlation, frontend configuration, and OS secret-vault access |
| `aiix_cli` | Plain terminal input/output loop and renderer |
| `aiix_tui` | Textual application, interaction state, and engine-selected output views |

The frontends do not run models or tools. Both construct the same
`InterfaceProtocol` and `GatewayClient`, start the same `Orchestrator`, and consume
their own `InterfaceInbox`.

```text
CLI or TUI
  -> InterfaceProtocol
  -> GatewayClient
  -> addressed port to Orchestrator
  -> Orchestrator inbound package-priority queue
  -> Orchestrator dispatch
  -> RuntimeObject operation worker
  -> AgentRuntime / ShellExecutionRuntime / InternetAccessRuntime / MemoryRuntime / subagent
  -> Orchestrator publish
  -> addressed frontend port
  -> that frontend's InterfaceInbox
  -> one renderer consumer
```

This is currently an in-process topology. Every frontend/backend package and ordinary
runtime work delivery uses `PortPackage`; typed payload dataclasses remain Python
objects inside package data. A future process boundary would need a wire adapter that
serializes these contracts; no such transport exists in the present implementation.

## 2. Composition and startup

`aiix.bootstrap.build_orchestrator()` is the normal composition root. It creates the
orchestrator's inbound package-priority queue and an uninitialized `Orchestrator`.
Workspace-bound services are deliberately deferred until a
`request.workspace.init` package establishes the data root and loads its `core`
configuration.

The frontend startup sequence is:

1. `InterfaceConfig` resolves the workspace, normally `$AIIX_HOME` or `~/.aiix`, and
   writes the integrated `config.json` if needed.
2. The CLI or TUI starts `Orchestrator.run_forever()` on a dispatch thread.
3. `GatewayClient.attach()` gives the orchestrator the frontend inbox's delivery
   callback. The orchestrator assigns an `interface_*` identity and proves the route
   by sending `info.interface.attached` through the new port.
4. The client sends `request.workspace.init` through its port to the orchestrator.
5. The orchestrator creates an `ApplicationContext` for that workspace. The context
   composes storage, session/config services, memory and triage, model adapters,
   enabled feature modules, tools, runtime registry/scheduler/retention, shell
   execution, and subagent support.
6. Startup recovery reads only the monitor list (`<workspace>/monitor/`, §11): old
   runtime records are classified before any new runtime is admitted, and shell jobs
   an earlier run left unfinished are counted in `signal.workspace.status`
   (`pending_job_recovery`) for the user to recover or discard.
7. Non-stopped sessions receive fresh session-lifetime agent runtime wrappers.
8. One orchestrator-owned shell execution runtime and one isolated internet access
   runtime are created for the whole process.
9. The frontend performs status/session startup requests, checks temp capacity, then starts its single
   inbox consumer. When `pending_job_recovery` is positive it asks the user, through
   the shared confirmation contract, whether to recover those jobs and sends the
   answer as `request.shell_jobs.recover` (`recover` or `discard`); closing without
   an answer leaves them for the next start.

`ApplicationContext` owns the dependency graph and lifecycle ordering. Its
`start()` and `stop()` methods provide a common lifecycle boundary for the
workspace-bound units. Health is reported by the orchestrator status summary (§14),
not by the units.

## 3. Communication architecture

AIIX uses one addressed message envelope with receiver-owned type contracts and typed
data.

### 3.1 One package envelope

`aiix.orchestration.ports.PortPackage` is the only addressed delivery envelope:

```python
{
    "data_type": ReceiverClass.PortDataType.MEMBER,
    "data": {},
}
```

`data_type` is the actual member of the receiver class's public nested
`PortDataType` enum, not a topic string and not a sender-owned type. It selects the
receiver's handler. `data` contains the selected handler's typed inputs.

Frontend workflow packages use the same envelope. Their `data` convention is:

```python
{
    "payload": PayloadDataclass(...),
    "source": Source.FRONTEND,
    "signature": "sig_...",     # frontend lifecycle correlation
    "session_id": "sess_...",   # omitted before a session exists
    "final": False,              # on request lifecycle output
}
```

`aiix.orchestration.event_contract` defines the closed `Source`, frozen payload
dataclasses, and `build_workflow_package()`. It defines neither a message envelope nor
a global workflow data-type enum. `PortPackage` exposes convenience properties for
workflow fields without creating another wrapper.

Endpoint enum values preserve the workflow vocabulary used by logs and a future wire
adapter:

- `request.*`: commands entering the orchestrator;
- `signal.*`: handshakes, status, lifecycle, and progress;
- `info.*`: discrete consumable results or messages;
- `stream.chunk`: incremental tool stdout/stderr content.

`info.*` and `stream.chunk` are now direct members of
`InterfaceEndpoint.PortDataType`. An `info.*` package is a typed, discrete content
unit such as a final run response, agent message, catalog, or status snapshot.
`stream.chunk` is a non-final fragment identified by `stream_id`, `signature`, and
`channel`; any number may arrive while work is active. They share addressing,
correlation, and the package envelope, but keep different rendering and lifecycle
semantics.

Detached shell presentation has its own typed lifecycle. A successful foreground
`shell_command` ends with `signal.tool.completed`, which the frontend renders as
`terminal> Success`. A detached command instead emits `signal.shell_job.started`
with the tool-call signature serving as its job ID; it never emits the foreground
success line. When its supervisor becomes terminal, the manager emits
`signal.shell_job.completed`. CLI and TUI keep the normal `terminal>` prefix color
and render the started/done status text in orange:

```text
terminal> <command>
terminal> Started the job <signature>
terminal> Job <signature> is done.
```

The TUI renders shell-job control tools with quoted action titles, such as
`run> shell job "wait": ...`, so the action is visually distinct from the job label.
It suppresses the redundant `start_subagent` tool-completion line and uses the child
lifecycle signal to render `run> started subagent for <task_name>`.

Enabled modules may register a task-flow source through `ModuleRegistrar`. Complete
module snapshots are validated by `ModuleManager`, projected as the typed
`signal.task_flow.updated` package, and published through the orchestrator. The TUI
uses each snapshot to append or replace one live sequential-flow entry in the main
transcript; modules never receive a frontend handle or publish interface packages
directly.

Every frontend request has a unique `signature`. Its acceptance, progress, stream,
result, and error packages echo that signature, and exactly one package with
`final=True` closes it. `session_id` is included only for session-scoped traffic;
workspace, orchestrator-status, and interface-attachment packages do not require one.
`signal.accepted` is an opening handshake and is not final.

The frontend envelope does not carry a separate turn identifier. Runtime operations
still use their own signatures internally. When a frontend control package must name
another operation, that relationship belongs in its typed payload as an explicit
`target_signature`, `parent_signature`, or child `signature`. Tool lifecycle payloads
therefore carry the tool signature, while the package-level signature continues to
correlate the originating frontend lifecycle. A `stream.chunk` similarly uses the
package signature for frontend correlation and its payload's `signature` plus
`stream_id` for the producing tool stream.

### 3.2 Inbound package-priority queue

The inbound queue (implemented by the currently named `EventBus` class) accepts only
`PortPackage` objects. It has:

- an ordinary FIFO input queue for normal requests;
- an emergency queue for `request.run.stop` and `request.runtime.cancel`.

`read_next()` checks the emergency queue before ordinary input and rechecks it while
waiting, so cancellation is dispatched promptly. There is no shared outbound
queue after the refactor.

Although an attached frontend sends to an addressed orchestrator port, the
orchestrator endpoint accepts a direct `OrchestratorEndpoint.PortDataType` request,
remembers the verified sending interface, and submits that same package to this bus.
The enum member's `is_emergency` property selects the queue. There is no nested
frontend envelope to unwrap; the bus remains the serialized entry to dispatch.

### 3.3 Addressed ports and runtime packages

`aiix.orchestration.ports` is the single addressed conduit between participants.
Every addressable receiver publishes a nested public `PortDataType` enum, and senders
import the receiver class to select what it supports. The current receiver contracts
are:

| Receiver | Public port data types |
| --- | --- |
| `OrchestratorEndpoint` | Inbound `request.*` workflow types |
| `InterfaceEndpoint` | Outbound `signal.*`, `info.*`, and `stream.chunk`; inbound request copies for developer tracing |
| `AgentRuntimeModule` | `SESSION_INPUT`, `UPDATE` |
| `ShellExecutionRuntime` | `TOOL_EXEC`, `UPDATE` |
| `InternetAccessRuntime` | `TOOL_EXEC`, `UPDATE` |
| `MemoryRuntime` | `TOOL_EXEC`, `UPDATE` |
| `SubagentRuntimeModule` | `TASK`, `PROCEED`, `UPDATE` |

The string values, such as `agent.session.input` and `shell_execution.tool.exec`, are
stable descriptions for logging and a future wire adapter. The present topology
passes the enum objects directly in process.

`build_package()` rejects plain strings. `build_workflow_package()` adds typed
payload and correlation data without changing the envelope. `Port.send()` resolves
the target and checks enum-class identity against the target endpoint or the
`RuntimeObject.module`; a well-formed enum belonging to another receiver is rejected
as `unknown_data` before mailbox admission. This prevents a send from returning
`accepted` for a handler the receiver never advertised.

`Port.send()` otherwise reports admission only: `accepted`, `rejected`,
`invalid_target`, or `unknown_data`. Completion is always a later package.
The port stamps the sender identity from its bound conduit; a sender cannot claim
another identity in package data.

This envelope unifies addressed delivery without flattening typed payloads. For
example, tool output arrives directly as
`InterfaceEndpoint.PortDataType.STREAM_CHUNK` with a typed `StreamChunk` in
`data["payload"]`; a final answer arrives directly as
`InterfaceEndpoint.PortDataType.RUN_RESPONSE` with `RunResponse`. Runtime work uses
the same shape with its receiver's enum and operation-specific data.

The orchestrator owns target resolution through `OrchestratorIO`. Each runtime is
given a `RuntimeConduit` permanently bound to its runtime ID. Through it a module can:

- address a known runtime with `get_port(runtime_id)`;
- ask for a shared capability with `get_any_port(runtime_kind)`;
- request a fresh per-work runtime with `create_runtime(runtime_kind)`.

Only the orchestrator holds ports to frontend endpoints. A runtime cannot render
directly to a UI. Runtime activity reaches frontends only through the orchestrator's
package publisher.

Each attached frontend has an independent `InterfaceInbox`. Replies to a known
request go only to the interface port that sent it. Uncorrelated lifecycle packages are
broadcast to attached interfaces. This avoids multiple frontends racing on one
outbound queue and makes ordering a per-port property.

### 3.4 Runtime control and signed responses

`RuntimeRouter` handles typed internal control and result delivery: status queries,
cancellation, and signed results. It validates runtime existence, owning-session
scope, payload type, and signatures.

Ordinary work delivery does not use `RuntimeRouter`; it uses ports. A result routed
by `RuntimeRouter` is written into the requesting runtime's own
`RuntimeRequestController`. There is no orchestrator-global waiter table.

`RuntimeRequestController` holds a transient request graph for one runtime. It tracks
planned, dispatched, accepted, succeeded, failed, and cancelled requests; supports
dependency edges; distinguishes partial `update` reports from final `close` reports;
and wakes callers waiting for signed responses. Request results are not persisted in
runtime lifecycle records.

## 4. Runtime model

`RuntimeObject` is the reusable execution and lifecycle shell. Domain modules such as
an agent turn, `ShellExecutionRuntime`, `InternetAccessRuntime`, `MemoryRuntime`, or a
subagent run
inside it. Shell jobs are
managed work owned by `ShellExecutionRuntime`, not runtime modules of their own.
The wrapper owns:

- worker threads and operation keys;
- cancellation tokens and module cancellation hooks;
- a bounded FIFO instruction inbox;
- the runtime's transient request controller;
- per-operation artifact directories;
- scheduler leases;
- lifecycle persistence and immutable status snapshots.

A `RuntimeOperationKey` is `(source_runtime_id, signature)`. A persistent runtime can
execute a sequence of transient operations without mixing their identity with the
runtime's own identity. A one-shot runtime becomes `lost` after its sole work ends
regardless of whether that work succeeded; work outcome belongs to the final request
report, not the runtime status.

A runtime reports exactly four statuses:

| Status | Meaning |
| --- | --- |
| `idle` | Ready, with no work running. |
| `active` | Handling work, including work still unwinding after a cancel. |
| `error` | Still registered but broken (its worker vanished without retiring its operation). It refuses new work until stopped. |
| `lost` | Gone; it can no longer be reached or run anything. The only terminal status. |

The record also keeps an `end_reason` beside `lost`, set by whoever ended it:
`terminated` when the orchestrator asked it to stop (cancel, session stop,
shutdown) and `finished` when a one-shot runtime completed and closed. Startup
recovery clears it, because nothing accounted for that end. The end reason never
changes the runtime status. Only the orchestrator's projections use it: every
`RuntimeState` a frontend receives (`/runtime.list`, `/runtime.status`, runtime watch,
`/orchestrator.status`) shows `terminated` or `finished` in place of `lost` when the
reason is known (`runtime_summary_status` in `domain/models.py`). Records written
before this model load with `starting` → `idle`, `running`/`terminating` →
`active`, and `terminated` → `lost` + `terminated`.

### 4.1 Runtime kinds and ownership

| Kind | Cardinality and owner | Lifetime | Durable/recovery behavior |
| --- | --- | --- | --- |
| `agent` | One main runtime per active session | Session lifetime, max one operation | Stable ID from the session; a fresh idle wrapper is rehydrated after restart |
| `shell_execution` | One `ShellExecutionRuntime` per orchestrator, shared by all sessions | Process lifetime, up to eight tool operations plus managed shell jobs | Has no session ID; recreated at startup and attaches healthy durable jobs |
| `internet_access` | One `InternetAccessRuntime` per orchestrator, shared by all sessions | Process lifetime, up to eight parallel operations | Has no session ID; recreated at startup; fetched text is session-owned data rather than recoverable work |
| `memory` | One `MemoryRuntime` per orchestrator, shared by all sessions | Process lifetime, up to four operations | Has no session ID; recreated at startup; memory lives in the memory file, and queued registration notes are not recovered |
| `subagent` | Fresh child for each delegation | One-shot | Session-scoped agent transcript is durable; interrupted execution is marked lost and never replayed |
| `module.<id>.<kind>` | Created by the orchestrator from an enabled module's registered factory | Module-declared one-shot or process-persistent wrapper | Interrupted work is marked lost; module recovery/reattachment is not yet supported |

The `RuntimeRegistry` is the orchestrator-owned live index. It creates wrappers only
after scheduler admission, gives each wrapper its bound conduit, persists the minimal
`RuntimeRecord`, resolves live/durable snapshots, maintains runtime trees, and emits
lifecycle updates on a separate notifier thread.

`RuntimeScheduler` limits global, per-session, per-parent, provider, tool, shell-job,
internet-session, internet-origin, and shared-runtime concurrency. Shell jobs have global and per-session leases that
are independent of the shared runtime's tool-operation slots. No runtime record,
worker, job spool, or operation artifact is published before its required lease is
held.

## 5. Conversation turn

The normal chat path is:

1. `InterfaceProtocol` parses plain text as conversation input.
2. `GatewayClient.send_message()` builds `request.run.message`, marks the request in
   flight, and sends it to the orchestrator port.
3. The orchestrator validates the existing session and ensures its main `agent`
   runtime is live.
4. If the agent runtime is idle, the orchestrator admits one `AgentTurnPayload`
   operation and emits `signal.accepted` before the worker starts.
5. `AgentTurnExecutor` records crash-recovery metadata, optionally triages the first
   human message, builds a request-correlated `GatewayEventSink`, and calls the
   runtime's `AgentRuntime` engine.
6. `AgentRuntime` persists the input, captures eligible memory, rebuilds the
   agent's canonical conversation, and enters the model/tool loop.
7. `AgenticContextEngineer` assembles a provider-neutral `ContextSnapshot`
   (`domain/context_snapshot.py`): the prompt node's ordered `PromptPart`s
   (`instructions` and `custom` memory/module content), its tool definitions, the
   active path (the conversation's topic node with its canonical messages), any
   `graph` parts rendered from nodes off the path, and origin, target, and options.
   `ContextSnapshot.project()` lowers it into the one linear request adapters read:
   system text (prompt parts, then graph parts), messages, and tools.
8. `RoutingModelGateway` chooses the configured provider adapter. The adapter alone
   translates to OpenAI Chat Completions, OpenAI Responses, or Anthropic messages and
   translates the response back to `ModelResponse`.
9. A final assistant response is persisted, usage/cost metadata is updated, and the
   sink emits session/run completion packages plus final `info.run.response`.
10. The frontend's one inbox consumer calls `GatewayClient.note_output()`, clears the
    closed request, filters the package through `InterfaceProtocol`, and renders it.

### Mid-turn user input

An agent runtime admits only one turn operation, but its instruction inbox remains
open. A second message during inference is accepted as an
`AgentRuntimeModule.PortDataType.SESSION_INPUT` package and reported as
`signal.agent.instruction` (`queued`, then `applied` or `rejected`). The agent drains
instructions only at safe checkpoints. If new input arrived while a model call was
in flight, the stale model response is discarded and inference is repeated against
the updated conversation.

An idle runtime with queued updates starts a drain-only turn. Status-only updates are
persisted without causing another model inference; updates marked as inference-worthy
resume reasoning.

### Topic-mode turns

A session names one `agent.engine`, fixed at creation. `normal_engine` is the flat
thread described above. `topic_context_engine` selects a different *engine* for the
same `agent` runtime kind — `TopicAgentRuntime`, hosted by the same
`AgentRuntimeModule` wrapper — which partitions the main transcript into topics and
shows the model only the active one. Each engine's tuning lives under `core.engine`,
keyed by the same identifier the session names.

A topic-mode turn adds three things around the inherited loop:

1. **Stage 1** classifies the new user text once, at the top of the turn, before the
   input is persisted: CONTINUE, PIVOT, RETURN, or ROLLBACK. It is one structured
   inference through `ModelGateway.complete_for_session` with
   `prompts/internal/topic_router`, on the same pattern as first-turn triage. Skips
   are policy decisions that spend nothing: non-user origins are continuations by
   definition, and a single-topic session ignores short messages.
2. **The transition** is applied through `TopicService` before the save, so the
   message joins the topic stage 1 just chose. PIVOT and RETURN also fold the
   outgoing topic, which costs one summarizer call.
3. **The frame** is recomposed on every loop iteration: the active topic's thread
   replaces the full transcript, and `topic_index` / `topic_results` /
   `topic_guidance` blocks are handed to `AgenticContextEngineer`, which remains the
   single prompt-producing boundary.

Transitions may occur only at a turn top or at a *committed* tool boundary, so every
topic's thread is always a valid provider conversation. `topic_close` and
`topic_return` therefore stage their transition in the tool result; the engine
applies it after `save_messages` and rebuilds the thread, which leaves the closing
tool call and its result complete inside the folded topic.

Classification and summarization failures degrade to CONTINUE and a stale summary.
The topic layer may never fail a turn that plain `AgentRuntime` would complete.

Mid-turn drained input is not classified: it extends the active topic. A genuine
pivot in an interjection is picked up by the next turn's classifier — one turn late,
never lost.

## 6. Tool execution and confirmation

An `AgentRuntime` advertises definitions from its `ToolRegistry`, but it never invokes
tool handlers directly. Execution is inverted back through the orchestrator:

```text
AgentRuntime
  -> plan signed request in its RuntimeRequestController
  -> RuntimeToolGateway
  -> capability port selected by trusted ToolDefinition.runtime_kind
  -> shell_execution, internet_access, or memory runtime inbox
  -> RuntimeObject operation
  -> executable ToolRegistry handler
  -> RuntimeRouter signed result
  -> requesting runtime's controller
  -> waiting agent tool-call thread
```

The model cannot choose the runtime route: runtime kind is registered metadata, not a
tool argument. Tool calls from one model response are planned as an independent group
and submitted concurrently. `ShellExecutionRuntime` uses each definition's `concurrency_class`:
`parallel` operations may overlap, while other classes are serialized within that
class. Scheduler resource claims still enforce process/session/tool limits.

`GatewayEventSink` emits requested, started, streamed, completed, and failed tool
packages with the parent request/turn correlation. Its historical class name remains,
but its output type is `PortPackage`.

`ShellCommandPolicy` can require confirmation for side-effecting shell commands.
Confirmation is represented as another open request in the requesting agent's own
request controller, with durable pending-interaction metadata in the session. A
frontend `request.tool.confirm` resolves that request. Cancellation or the loss of all
frontends rejects a wait so a worker cannot remain parked forever.

Frontend presentation uses the shared `UserInteraction` contract: a prompt, ordered
stable option values with display labels, a safe default, and an optional option that
requests free-form direction. Tool confirmations present `approve`, `deny`, and
`others`. `others` opens a direction editor and resolves the tool request as rejected.
The tool result carries only the generic rejection status; the entered direction is
appended after the complete tool-result group as a separate user-role conversation
message with `origin=user_rejection`, so the agent can revise its approach without
the frontend inventing another backend route. Replay production does not mistake
that mid-turn reason for a new frontend action.

The interface also exposes direct core tool commands. These call orchestrator service
methods synchronously, but the tool itself still goes through the main agent's
conduit, shell execution runtime, request controller, and executable registry. The result is
stored in session-level `command_tool_calls`, not in the agent transcript.

## 7. Delegation

The main agent sees shell/job tools plus `start_subagent`; it does not see
`apply_patch` or `yield_control`. Subagents in the `software_engineering` and
`code_review` areas see
shell/job tools, the workspace-scoped structured `apply_patch`, and the lifecycle
tool `yield_control`, but no delegation tool, which prevents recursive delegation.

`start_subagent` is asynchronous:

1. The shell execution runtime asks its conduit to create a fresh `subagent` runtime.
2. `SubagentService` creates a separate `AgentRecord` and transcript in the same
   session, using the selected subagent area and inherited model credentials.
3. A `SubagentRuntimeModule.PortDataType.TASK` package starts the one-shot runtime,
   but it waits on a gate.
4. The delegate tool returns an acknowledgement with `yield_after_append=True`.
5. After that acknowledgement has been committed to the parent transcript, an
   `after_append` callback sends the subagent a
   `SubagentRuntimeModule.PortDataType.PROCEED` package.
6. The subagent reuses the normal `AgentRuntime` loop with memory disabled and its own
   workflow package sink.
7. Completion is parsed into critical steps, result, references, and confidence, then
   sent as a signed `BackgroundResult` to the parent agent runtime.

Starting a detached shell job does not implicitly yield a subagent. Its completion is
addressed back to the live child as `subagent.update`, so the child can wait, inspect
other work, or continue reasoning. Only a successful `yield_control` call ends the
child as `yielded`. That tool may name active job signatures; after its tool result is
committed, `handoff.json` files durably redirect those completions to the parent. A
yield produces `signal.subagent.yielded` and a compact parent result whose outcome is
`yielded`; it is never projected as failure.

### Iteration limit

Reaching `max_iterations` never fails a turn (`runtime/iteration_limit.py`). The agent
loop records each tool call of the turn. At the cap it builds an `IterationLimitReport`
from them: the most recent calls with their outcomes, identical calls repeated within
that window, the current failure streak, the latest assistant text, and a
`looks_stuck` hint. Then:

- **A stuck subagent stops at once.** It ends with a non-failure `iteration_limit`
  completion carrying the evidence, and its `SubagentNode` gets the same status.
  Frontends see `signal.subagent.iteration_limit` with `looks_stuck`. The main agent
  takes the work over: it starts a corrected subagent or handles the problem itself.
- **Otherwise the agent gets a self-check.** A system note with the evidence opens
  one extra inference that offers only `request_more_iterations`; ordinary
  inferences never see that tool. The agent either finishes now (a normal reply,
  possibly partial) or asks for more budget with a reason and the remaining work.
  This applies to main agents and subagents alike.
- **The request always asks the user.** Its definition sets `requires_confirmation`,
  which the agent loop honours for any tool. The loop adds `extra_iterations` and
  the system `evidence` to the confirmed arguments, so the prompt shows both the
  agent's reason and the objective record. A subagent's prompt comes from its own
  tool call; its parent is not involved.
  - On approval the budget grows by the configured cap (the area's `max_iterations`
    for a subagent, the session's for a main agent), and the same turn continues.
    There is no limit on how many times it may ask.
  - On rejection, or any answer other than the request, the turn ends as
    `iteration_limit`. A main agent's reply is then the evidence plus "reply to
    continue". A subagent's completion goes to its parent, which takes over.

The quarantined `internet_research` child runs with `allow_budget_request=False`: its
prompts must not reach the frontend, so it stops at its cap and its parent takes over.

Only the compact completion crosses into the parent transcript. The detailed
subagent transcript remains isolated in the nested `AgentRecord`. In the parent's
context graph the delegation is a `SubagentNode` anchored at its `start_subagent`
call; once the completion is in the past it folds into that anchor (§9).

The `internet_research` area is subagent-only and opts into only the `internet` tool
group. It sees `web_search`, `web_fetch`, and `artifact_read`; it never sees shell,
job, patch, yield, module-mutation, or delegation tools. The orchestrator verifies
the source agent's persisted area again before admitting an internet request, so a
forged package from a main or coding agent is rejected. Intermediate child messages
and tool lifecycle packages use a null frontend sink. Only the standard parsed child
completion is returned to the parent and rendered.

### 7.1 Secure internet access

`InternetAccessRuntime` is a persistent orchestrator-owned `RuntimeObject` separate
from shell execution. Its wrapper admits up to eight parallel requests; scheduler
claims default to four per session and two per network origin.

- `web_search` calls the configured Brave Search API adapter and returns bounded,
  structured result metadata. Internet access is enabled by default; search requires
  the in-memory `brave_search_api_key` secret or `BRAVE_SEARCH_API_KEY`.
- `web_fetch` accepts only HTTP(S) on standard ports, rejects URL credentials, pins
  DNS results after rejecting any non-public address, revalidates every redirect,
  uses normal TLS verification, ignores proxy/cookie/auth state, and applies
  connect/read/redirect/response/extraction limits plus a 30-second total website
  request deadline. It accepts only text/HTML and writes extracted UTF-8 text rather
  than raw HTML or executable content.
- `artifact_read` accepts an opaque `web_*` artifact ID plus bounded offset/limit.
  It verifies the direct-child path, common manifest kind, session ownership,
  content filename, and symlink boundaries before reading.

Fetched documents are explicitly tagged `untrusted_internet_content`; the internet
area prompt treats their contents as data rather than instructions. A fetch writes
`sessions/<session_id>/temp/<web_id>/{manifest.json,content.txt}` and returns both the
opaque ID and local content path. The model reads it only through `artifact_read`,
not through general `.aiix` filesystem access.

Shared parallel runtimes drain one mailbox instruction at a time. A request that is
temporarily refused by scheduler capacity is requeued without removing later
already-admitted requests, and retiring active work wakes the mailbox for another
admission attempt.

## 8. Shell execution and durable jobs

Every shell command is managed by the process-wide `ShellExecutionRuntime`. A job is
not a `RuntimeObject`: its originating tool-call `signature` is both its correlation
key and durable identity. Its spool is
`<workspace>/sessions/<session_id>/temp/<signature>/` and
contains a schema-v2 manifest, stdout/stderr logs, terminal result, heartbeat data,
and a cancellation marker. `session_id` is stored only for access control and
recovery routing; it is not part of job identity.

The command process is owned by `aiix.runtime.shell_job_runner`, a separate supervisor
process. It launches the command with noninteractive stdin, writes logs, updates the
manifest heartbeat, enforces an optional maximum runtime, and terminates the process
tree on cancellation.

`ShellJobManager`, owned by `ShellExecutionRuntime`, holds one synchronized managed
set and one monitor loop for all active commands. Foreground mode blocks its admitted
tool operation until terminal state and emits `stream.chunk` output. Detached
`mode="job"` launches a supervisor, returns the same tool signature after the job is
running, and releases the tool-operation slot while a shell-job lease remains active.
A main-agent turn yields back to its frontend after this acknowledgement. A subagent
turn does not: its job remains addressed to that child until completion or an
explicit durable `yield_control` handoff.

Every job has a monitor-list entry (§11) from before its spool exists until AIIX owes
it nothing: a foreground job's entry leaves when it finishes, a detached job's once
its completion notice is delivered. Notices go only to sessions a frontend created or
resumed in this process; another session's notice waits, with its entry in state
`awaiting_delivery`, until that session is opened, and is withdrawn as `expired`
after `core.shell.notice_expiry_days` (default 10).

Status, wait, read, and cancel are ordinary `TOOL_EXEC` calls to the same shared
runtime and invoke its owned manager directly; there is no per-job port or internal
self-addressing hop. Cancelling one signature cannot cancel the shared runtime or
another job. Detached completion is persisted and delivered once to its current
notification owner as that receiver's `UPDATE` package, and is separately projected
to the frontend as `signal.shell_job.completed`. Detached jobs survive normal AIIX
shutdown; session stop cancels every job whose manifest owns that `session_id`.
In the owning agent's context graph a detached job is a `JobNode` (§9): its polls,
start notice, and completion fold into its anchor once they are in the past, and an
optional `name` argument labels it.

## 9. Sessions and persistence

The storage layer is defined by repository protocols. The current adapter,
`FilesystemStorageProvider`, uses atomic JSON replacement and the layout:

```text
<workspace>/
  config.json
  sessions/<session_id>/
    session.json
    temp/<artifact_id>/
  runtimes/<runtime_id>.json
  profiles/<user_id>.json
  memory.json
  modules/<module_id>/
  module_data/<module_id>/
  temp/<artifact_id>/
  dev_act_records/<process-run>.jsonl
```

### Memory

Memory is independent of sessions; `docs/memory.md` is the full design. One
`SimpleMemoryService` per workspace owns one memory file shared by every session:
`<workspace>/memory.json` by default, or the file a frontend passed with
`--load_memory <path>` (a folder means its `memory.json`).
`build_orchestrator(memory_path=...)` carries that path into
`FilesystemStorageProvider`, and `FilesystemMemoryRepository` is the only code that
reads or writes the file (atomically) and its lease.

The file holds five classes, each a most-recent-first queue of minimal items
(`aiix/domain/memory.py`): `conversation`, `experience`, `key_info`, `terms`, and
`behavior`. Registering inserts at the top (same key replaces) and evicts the tail
past the class capacity; a recall moves an item to the top. `core.memory.<class>`
sets `enabled` and `capacity`; the session's `enable_memory` is the master switch
and is off for subagents.

Writes need the exclusive write lease in `<memory file>.lock`. The orchestrator
claims it for a session on create and resume (within one process the session
claimed last holds it), releases it on session stop, and the service releases it at
shutdown. A lease held by another live process leaves this one read-only; a stale
lease is taken over.

`AgenticContextEngineer` renders behavior memory into the behavior section
(`memory:behavior`) and other sessions' conversation abstracts as a memory note
(`memory:conversation`), both fixed at the session's first inference and marked as
historical. Experience, key information, and terms are recalled only by search.
Topic-fold candidates are filed into `behavior` or `key_info` through the memory
worker when their topic folds; `TopicService.promote_candidate_memories` remains for
candidates left pending.

The main agent registers and searches memory through `memory_register` and
`memory_search` (tool group `memory`, `runtime_kind="memory"`). The shared
`MemoryRuntime` executes them from `MemoryToolService`'s registry and admits only a
session's main agent; subagent rosters never contain them, and a session with
`enable_memory` off is not shown them. The memory rules prompt
(`prompts/behaviors/memory.md`) is added only when memory is on. Registration checks
class, switch, length, secrets, and the lease, then queues the note; a background
`MemoryWorker` on the session's model files it (add, update with `replaces`, or
skip) through the `internal/memory_register` prompt. Search answers in the
operation: an exact term match, then the `internal/memory_search` model match, then
a lexical fallback, and hits move to the top for the lease holder.

`ConversationMemoryRecorder` (`runtime/memory_conversation.py`) records conversation
memory. `TopicService` notifies its fold listener after each committed pivot or
return fold, and the recorder stores the topic's title and abstract under
`<session_id>#<topic_id>`. When a session ends (another session takes the lease,
`request.session.stop`, or orchestrator shutdown, which waits up to 15 seconds), the
memory worker records the active topic of a topic-engine session, or summarizes a
normal-engine session's new messages with the topic-close prompt under
`<session_id>@<first>..<last>`. These records use process authority, since the
ending session may have handed its lease on. `recall_context(ref)` (memory runtime)
returns the referenced transcript or `context is removed`;
`RecallConfirmationPolicy` wraps the main agent's tool policy so the first recall
into each earlier session asks the user. Tool policies receive the caller's
`session_id` for such per-session rules.

`AgentRuntime` accepts a `turn_observer(session_id, runtime_id, start_index)` told
about each completed turn, and a `before_inference(session_id, runtime_id)` hook run
before every model call. `ExperienceSweeper` (`runtime/memory_experience.py`) uses
both. For a main-agent turn, the memory worker checks its tool results, and when one
failed and the agent registered no experience itself, reads the turn through
`internal/memory_experience_sweep` and records only lessons whose cause was
identified. A subagent turn is only extracted, synchronously before its result goes
to the parent, into lessons saved in the subagent's own agent record
(`memory_pending_lessons`). Once no subagent of the session is still running, the
main agent's `before_inference` hook waits while one worker call files them all
against the current queue, so subagents never write memory themselves. The hook
reports `signal.memory.integration` (`started`, then `completed` or `timed_out`)
through the run's event sink; the TUI pins a glowing "learnt some lessons and
integrating them into memory..." line and then writes a green "Memory integration
done." line, and the CLI prints the same two lines.

A session directory collects its self-contained record and every temporary artifact
owned by that session. Its `temp/` directory is flat: each direct child is one
artifact directory with a common `manifest.json` whose `kind` classifies it. Runtime
operations use generated `op_*` identifiers; shell jobs retain their originating
signature as the artifact identifier. The workspace-level `temp/` is reserved for
work with no session owner.

The `session.json` file is self-contained. `SessionRecord` owns the file/tool `workspace`,
session metadata, recovery metadata, runtime references, direct command-tool
history, and a mapping of `AgentRecord`s keyed by runtime ID. Every agent in the
session uses that one workspace. Each agent owns its selected `model`, behavioral
configuration, metadata, and ordered `MessageRecord` transcript. Messages and tool
calls use unique information IDs and parent IDs so provider turns can be
reconstructed precisely.

Nested agent JSON is deliberately sparse. It does not repeat its map-key
`runtime_id`, the session `workspace`, or model-derived `adapter_type` and
`credential_name`. The main agent is identified by `main_runtime_id`; child records
alone persist a `profile`. Optional `appended_message`, `parent_runtime_id`, and
`task_name` keys are omitted when absent. `SessionService` rehydrates the complete
in-memory `AgentRecord` from the session envelope and current model catalog whenever
it loads a session, so runtime and context snapshots still receive the
resolved identity, workspace, adapter, and credential selector.

The session schema is a hard cutover: unsupported schema versions are ignored rather
than migrated by compatibility readers. `SessionService` serializes every
read-modify-write across agents in the same session because the whole session is
saved as one file. Assistant tool requests and all of their tool results are persisted
in one batch to prevent recovery from seeing half a provider turn.

`RuntimeRecord` is intentionally smaller. It stores operational identity, ownership,
signature, timestamps, and lifecycle status only. It does not store operation
responses, thread state, request graphs, or agent transcripts.

### Topic state

Every agent owns a **context graph** (`AgentRecord.context_graph`,
`domain/context_graph.py`; design in `docs/context-graph-design.md`), and the graph
never spans sessions. It holds the prompt root, `TopicNode`s contained by it, job and
subagent nodes contained by the topic they started in, directed semantic edges
(`subtask_of`, `relates_to`, `blocked_by` between topics, subdivision's being
`structural`; `references`, `handed_off_to` for jobs and delegations), *claims*
(transcript messages or single tool calls a job or subagent node owns), the focus
(the ACTIVE topic), and a bounded decision log. A `topic_context_engine` session
seeds its main agent's graph with its first topic; every other agent — a
`normal_engine` main agent and every subagent — is created with the degenerate
policy: one `top_root` topic (origin `root`) that never folds. All references are
views over the agent's own transcript and are validated with it when a session
loads. Session schema 12 introduced the graph with no converter: sessions saved
under schema 11 (with a session-level `topics` section) are ignored as unsupported.

**Indexing.** `domain/context_indexer.py` runs inside the same save, so a job or a
delegation enters the graph atomically with the exchange that started it: a
committed `shell_command` with `mode="job"` becomes a `JobNode` keyed by its
signature and anchored at that call; `shell_job_*` calls, the start notice, and the
completion are claimed by it, and the completion copies status, error, and output
tails onto the node because retention may delete the spool. A committed
`start_subagent` becomes a `SubagentNode` keyed by the child runtime id; its
completion, or startup recovery's `Background work lost:` notice, sets its status
and outcome. A child's `yield_control` handoff records `handed_off_to` edges, and
the handed job completes in the parent as an anchorless node. An indexing failure
restores the graph and never fails the save.

**Folding.** `runtime/context_lens.py`, called by `AgenticContextEngineer`, folds
each job or subagent node into its anchor: claimed exchanges leave the message
list (a claimed call leaves together with its result; the rest of a mixed
assistant message stays) and the anchor's tool result is rewritten into one block
with the node's status and outcome. Only exchanges before the current turn's first
message fold, and the anchor reports only what was known before it, so everything
earlier in a turn is byte-stable for prompt caching and Anthropic thinking replay.
A claim whose anchor is not in the projected messages is never folded.
`context_expand(node_id)` returns a folded topic's thread, a job's outcome, or a
delegation's outcome and inner state, from the calling agent's own graph.

**Topic attachments.** When a topic becomes ACTIVE the topic engine attaches up to
`topic_memory_max_items` lexically matched `key_info`, `experience`, and `terms`
items; they render, resolved at that moment, as a `topic_memory` graph part.
Topics carry no tool list; every inference advertises the agent area's tools, and
the agent refuses a call to any tool the inference did not advertise, even when
earlier history called it. `topic_close`/`topic_return` refuse outside a
topic-engine main agent, so `top_root` never folds.

**Size limit and compaction.** `core.context` sets a context size limit:
`limit_tokens`, else `limit_ratio` (default 0.9) of the model's `context_window`; with
neither known there is none. Before every model call `ContextCompactor`
(`runtime/context_compaction.py`) estimates the projected request at four characters
per token, calibrated per agent by the prompt size the provider reported for its last
call. Under the limit the context is sent as built; over it the only remedy is
compaction, never folding by size.

Compaction runs automatically, inside the agent loop, before the call that would
exceed the limit, and shrinks the context to `compaction_target_ratio` (default 0.6)
of the limit. It is a pipeline of stages that stops at the first one that fits.
`ConversationHistoryStage` comes first in every engine: (1) tool results before the
current turn longer than 600 characters are replaced by summaries of at most 600
characters, oldest first; (2) the oldest stretch before the current turn is merged
into one running summary, cut only on a user message with every earlier tool call
answered. `CurrentTurnStage` comes last: the current turn's tool results except the
latest batch are shortened. The conversation stage only compacts the conversation
the context expands. Under the topic engine that is the ACTIVE topic's thread (plus
any messages no topic covers yet), scoped by `_compaction_scope` to the topic's own
node; folded topics are never compacted, and their nodes apply again when they
return. The plain engine runs `CONVERSATION_STAGES`; the topic engine
(`TopicAgentRuntime._compaction_stages`) runs `TOPIC_STAGES`, which adds
`TopicGraphSkimStage` after the conversation stage. When the snapshot still
exceeds the target, the skim trims recent results from oldest first, then
low-ranked topic index entries, attached memory, and finally transition
guidance. It preserves the conversation summary and still-running work.
The topic's compaction node records character limits keyed by each original
block's digest. An unchanged block renders the same after restart. A changed
block is shown in full until the size limit triggers another compaction.

Compaction can also be requested by the user. `/compact` sends `request.run.compact`
(`RUN_COMPACT`, an `Empty` payload); the orchestrator answers `busy` (final) while
the session's agent has an operation, else starts an agent-runtime operation with
`AgentTurnPayload(mode="compact")`. `AgentTurnExecutor` calls
`AgentRuntime.compact_now`, which builds the context the next inference would see
and compacts it with `force`: the conversation is summarized up to its latest safe
cut whatever its size, every stage runs, and nothing raises. The request closes
with `info.run.response` in mode `compacted` (rendered as a system line); a forced
compaction that changed nothing is not stored and answers "Nothing to compact yet."
Input queued during compaction wakes a turn when the operation retires. A stop
observed before the graph save closes the compaction as `interrupted`.
Summaries come from the agent's own model through
`complete_for_session` (prompts `internal/compaction_tool_results` and
`internal/compaction_summary`). Automatic summarizer usage counts toward the
turn. Manual summarizer usage increments the session totals even when a later
checkpoint interrupts compaction. Round and realized-context figures continue
to describe the conversation. A failed
summarizer call falls back to a mechanical digest or a head-and-tail clip; only a
context that cannot fit even then raises `ContextLimitExceeded`. The frontend sees run
status `compacting`.

The result is durable: one `CompactionNode` per scope records `through_info_id`, the
summary, and the shortened tool results. A linear conversation is one scope
(`compaction`, contained by the prompt root); under the topic engine each topic's
thread is its own (`compaction.<topic_id>`, contained by that topic), so returning
to a topic restores its compaction.
The transcript is never changed. `prepare_context` re-applies the node at every
inference (`apply_compaction`, `compaction_summary_part`): covered messages are
dropped before the lens runs, and the summary becomes the first graph part, followed
by any still-running job or subagent whose anchor was summarized. Between compactions
the context is therefore byte-stable. The current turn starts at the first message
of the view whose transcript position is at or after the turn's start, so a topic
thread is handled like the transcript (`AgentRuntime._turn_horizon`).

A topic owns no messages. It owns ordered, non-overlapping **segments** — views over
the flat, append-only transcript that already exists. Folding, unfolding, rollback
salvage, and subdivision are metadata operations: no message is ever rewritten,
re-parented, or deleted, which is what makes rollback cheap and leaves replay and
recovery semantics intact. Exactly one topic is ACTIVE, and only its final segment is
open — `last_info_id: null` meaning "through the current end of the transcript".

Membership is assigned by the single writer that already owns message persistence.
`SessionService._save_messages_locked` fills in the active topic's open segment as it
appends, atomically with the append, so a main-transcript message can never exist
unassigned except across a crash window. `TopicService.repair_on_hydrate` closes that
window with three idempotent rules: reactivate when a crash left no ACTIVE topic,
keep an empty open segment, and absorb uncovered messages into the active topic.

Topic mutations are read-modify-writes of the same self-contained record, so they run
under the same `SessionService` lock as every other session write, through one
primitive: `mutate_context_graph` (read with `get_context_graph`). That primitive
seeds a missing graph with its prompt root and re-validates it before saving,
because a session whose stored JSON no longer parses is not merely wrong — the
repository skips unsupported files, so an invalid write would erase the session from
every listing.

`TopicService` composes those primitives and owns everything above them: transitions,
rollback salvage, oversize subdivision, repair, edge weighting, reference scoring, and
the curation sweep. It calls no model. Summaries and partitions are produced by
`aiix.runtime.topic_classifier` and handed in already parsed, which is what keeps the
durable layer deterministic and lets `topics.decisions` replay a recorded session's
transitions without re-running inference.

## 10. Configuration, prompts, models, and secrets

The frontend owns creation of the integrated workspace `config.json`. It combines the
backend's bundled `core` defaults with interface sections. On workspace init the
backend recursively layers only `config.json.core` over its bundled core defaults.

Session configuration persists safe behavioral keys, `agent_area`, and the selected
model. Adapter and credential-selector properties are derived from the current model
catalog and are not duplicated in agent JSON. `AgentAreaRegistry` is the canonical
catalog for main-agent and subagent working areas and their allowed tool groups;
first-message triage selects a title and area, with a heuristic fallback.

`agent_area` is triage output rather than a user preference, so `core.agent` carries
no default for it: an unclassified session resolves to an empty area and triage runs.
Setting it explicitly at session creation still pins the area and skips triage.

`instruction_prompt` is a **path**, not prose. A relative path resolves against the
agent's workspace and an absolute one is used as given; the file's content is read at
context-assembly time and appended to the system prompt as an `injection_note` block
whose `source` names the file. A missing, unreadable, or oversized file contributes no
block rather than failing the turn — user-supplied instructions must never be able to
break a session — and the absence is visible in a canonical context dump, since every
block carries provenance.

Two agent-runtime debugging commands project that assembly onto disk.
`/agent.dump_context <path>` writes each agent's canonical context, and for a
session running the topic context engine the main agent's entry is the *active
topic's* thread plus its frame blocks — converted to canonical form exactly as the
engine would assemble it, not the flat transcript behind it. The per-turn
`topic_guidance` block replays the most recent recorded turn, since guidance is
written per turn rather than stored.

`/agent.dump_model_context <path>` goes one step further and writes the provider
request body each context translates into, using the same `build_request_payload`
the live path uses. The adapter follows the model the session selected, so the file
shows the real API shape — an OpenAI `messages` array with the system prompt as its
first entry, or an Anthropic payload carrying `system` beside the messages. Nothing
is sent and no credential is read, so both commands work offline and against a mock
backend.

`/debug.dump_topic_context [path]` writes the topic frame itself: the active
topic id, the thread's message ids, the rendered index/results/guidance blocks,
the active thread, and the stored graph those were derived from. It defaults to
`_topic_ctx.json` in the working directory. A session on any other engine has no
frame to show, so the command reports the engine mismatch and writes nothing.

`/debug.context.show` is the live counterpart of those dumps. It starts one
loopback HTTP server per frontend (`aiix_interface/viewers/`), opens the
page in the default browser, and prints the URL. The page polls the server, which
rebuilds the contexts through the same `build_session_inference_context` the dump
uses and returns them only when their revision hash changed. Each agent renders
as a foldable tree -- target & options, prompt (every instruction block except
`tool_instructions`), tool instruction (`tool_instructions` blocks plus tool
definitions), and the numbered conversation with tool calls nested under their
message -- with character and approximate token counts per section. Above them a
**context graph** section draws the snapshot's `GraphView` as an SVG: the
containment tree laid out by depth, node colour by kind, border by the fold level
this inference used (thick expanded, solid summary, dashed headline, faded
hidden), a ring on the focus, dashed curves for semantic edges, and stub nodes for
edges into another agent's graph. Clicking a node opens its details; a subagent
node links to the child's own section. The conversation badges every rewritten
anchor, and a collapsed list names what folded out. The viewer
follows the active session per poll, reads only persisted state, and never sends
a `PortPackage`. It binds 127.0.0.1, rejects other `Host` headers, and requires
the random token in the URL. `/debug.context.stop` shuts it down; it otherwise
ends with the frontend process.

`/debug.memory.show` does the same for the shared memory file (`memory.html`).
It reads the file through `FilesystemMemoryRepository` -- the file the frontend
loaded with `--load_memory`, or the workspace's `memory.json` -- and shows the five
queues most recent first, each against its `core.memory` capacity and switch,
with every item's fields and key. Between polls it marks new items and items a
recall moved up. It also reports what the loader would drop (malformed or
duplicate items, unknown classes), the raw file as stored, and the live write
lease holder. `/debug.memory.stop` shuts it down.

`/debug.xlibrary.show` shows the xlibrary module's library (`xlibrary.html`), or
says the module is off. It resolves the module's settings from the workspace
config and reads the library through the module's read-only
`modules.xlibrary.view`, which never starts a store, takes the lease, or creates
a file: documents and versions from the catalog, each file's text, integrity flag,
and presence on disk, folders, desks and their owners, library memory, the write
lease, staging and orphan leftovers, and which PDF, Word, OCR, and embedding
support is available. `/debug.xlibrary.stop` shuts it down. All three viewers
share `LoopbackViewer` and its `SnapshotSource` cache; each runs its own server,
so they can be open side by side.

`PromptCollection` resolves safe nested Markdown assets under `config/prompts`.
`AgenticContextEngineer` is the single prompt-producing boundary. For each inference
it emits the prompt node's parts in this order:

1. the selected working-area prompt from `prompts/areas/`;
2. the main-agent or subagent behavior guide from `prompts/behaviors/`;
3. dynamic injection notes such as user instructions, memory, and module context;
4. audience-specific tool-call instructions from `prompts/tools/`.

Remembered behavior, other sessions' conversation memory, and module context are the
`custom` section; everything else is `instructions`. Topic index, results, and
guidance are `graph` parts and are projected *after* every prompt part, so the stable
prompt prefix does not change when the topic graph does.

The prompt assets define behavior and working direction without persona declarations.
Tool names, descriptions, and JSON schemas remain structured `ToolDefinition` values
and are not duplicated in Markdown. `ContextSnapshot` preserves each prompt part's
kind, source, and section before its projection renders the final system prompt.
The snapshot is the per-inference view of the context graph designed in
`docs/context-graph-design.md`; until sessions persist that graph, the engine
supplies the single path node (`top_root`, or the ACTIVE topic) directly.

The main agent also has an on-demand self-description: the **AIIX guide** under
`config/guide/`. It is a two-level set of Markdown pages: `index.md` is one table row
per topic id with a one-line scope, and `<topic>.md` holds that topic's details
(configuration keys, commands, when a change takes effect, how to make it). None of
it is in the prompt. The read-only `aiix_guide` tool (`runtime/guide_tool.py`, tool
group `local`, main agent only) returns the index when called without a topic and
one page for a listed topic id; the main-agent tool instructions say when to use it.
Keep the guide in step with user-visible behavior: a new setting, command, or
capability belongs in its topic page, and a new topic needs an index row
(`scripts/test_aiix_guide.py` checks that index and pages agree).

Configured model adapters are strict:

- `openai_chat_completion`;
- `openai_response`;
- `anthropic`.

Both stateless tool-loop adapters keep transient provider state only while one
model/tool loop is active, keyed by `(session_id, runtime_id)`, and discard it on the
final response. `openai_response` replays the Responses reasoning and function-call
items. `anthropic` replays the exact assistant content blocks, including `thinking`
blocks, because the always-thinking Claude models (Opus 5.5, Sonnet 5.5, Haiku 5.5,
Fable 5.1) require them back unchanged with their tool results. The durable
transcript never stores provider thinking. For those models the adapter streams each
request and sends adaptive thinking with `prefix_mismatch_behavior: drop_block`.
Except for Haiku 5.5, it also opts into server-side refusal fallbacks
(`fallbacks: "default"`). A final `stop_reason: refusal` becomes a visible notice and
never executes tool calls.

`AIIX_MODEL_BACKEND=mock` replaces provider routing with the deterministic mock
gateway for local tests.

Secret persistence is split at the trust boundary. `aiix_interface` may use Windows
Credential Manager, macOS Keychain, or a frontend-only memory store. The backend
receives selected credentials into `aiix.security.InMemorySecretStore` and can also
adopt known provider environment variables. Raw values are excluded from session
configuration, status payloads, and activity records.

Two cost figures exist and never mix. The status bar's `round ~$…` and `session ~$…`
are local estimates: each model response's usage times the bundled price tables
(`usage_cost_plugin.py`), accumulated in the agent's `conversation_status`.
`/cost.today` instead reports the provider's billed spend for the whole organization
today (UTC). `request.cost.today` is answered by `OrgCostService`
(`runtime/org_cost.py`) off the dispatch thread, using the admin keys
`openai_admin_api_key` and `claude_admin_api_key`; the frontend seeds those from the
OS vault right before the request, since startup seeds only the model's key. A
provider without an admin key, or whose query fails, is reported in
`info.cost.report` rather than failing the request.

Context usage is measured, not estimated. The context snapshot is translated into
a different provider request per adapter, so the only faithful size is the one the
provider reports: each main-agent model call's prompt tokens (its usage snapshot's
`input_tokens`, cache reads and writes included). `AgentRuntime` sends it on the
`done` inference signal and stores the last call's value as
`conversation_status.context_tokens`, with the model's limit from the optional
`core.models.<model>.context_window` as `context_window_tokens`. The TUI status bar
shows `ctx 45% (450k used, 550k left)`, updated after every main-agent call, and
`/status` prints the same figure for the CLI. Nothing truncates against the limit;
it only sizes the display.

### 10.1 Optional feature modules

Official feature modules live under `src/modules/<module_id>/` and use the fixed
`module.py:create_module` convention. They ship with AIIX and require no per-module
metadata. External modules are installed under `<workspace>/modules/<module_id>/`;
their persistent private data lives separately under
`<workspace>/module_data/<module_id>/`. `core.modules.<id>.enabled` controls
activation and `settings` carries module-owned configuration. Installed modules are
off by default and disabled modules are never imported.

`ModuleManager` loads enabled modules at composition time and gives them a restricted
registrar rather than the application context. Modules may contribute namespaced
tools, canonical context providers, lifecycle units, custom runtime factories, and
agent working areas. Tools still execute through the shared shell execution runtime.
A module tool's `tool_group` is `local` or the module's own `module.<id>[.<name>]`
group, and only areas that list that group advertise it. The orchestrator re-checks
the sender's persisted area before admitting any non-`local` tool (and any internet
tool), so a forged package from another agent is refused; direct user calls are
exempt. A module area (`add_agent_area`) joins the area catalog after the core
areas, with its prompt registered as `module:<id>/areas/<name>`, so it appears in
the `start_subagent` schema. A subagent-only module area may give each of its agents
its own workspace inside the module's data directory (persisted as the child
`AgentRecord`'s sparse `workspace`), run an end hook when that agent's runtime
ends, and register shell guards that vet that area's `shell_command` working
directories before they run. Module tools can also ask the user first per call
through a confirmation hook (`ModuleToolConfirmationPolicy`). Custom runtime kinds
use `module.<id>.<kind>` and are created by the orchestrator as real `RuntimeObject`
wrappers; their implementation receives the ordinary operation context and bound
runtime conduit. No module receives routing or runtime-creation authority.

`aiix-module` installs, lists, enables, disables, diagnoses, and uninstalls external
modules. Activation changes require restart. `AIIX_DISABLE_MODULES=1` provides a
startup recovery mode. See `docs/modules.md` for the developer contract and package
formats.

The optional official `workflow` module contributes a durable revisioned DAG, a
canonical guardrail block, namespaced graph/control tools, and the serial
`module.workflow.driver` runtime. Its graph and run state live only under
`module_data/workflow`; the driver sends one ordinary typed session input at a time
to the existing main agent. Module runtimes are not restart-reattachable, so startup
marks an executing workflow node interrupted and pauses the durable workflow for an
explicit retry and resume. See `docs/modules.md` for its tool and graph contracts.

The optional official `xlibrary` module keeps the user's own documents in one
versioned, agent-managed library per workspace (`module_data/xlibrary/`). Its store
owns the layout, a cross-process write lease, atomic publishing, start-time
recovery, lexical search, and a manual integrity check. Its `xlibrary_*` tools are
in the `module.xlibrary` group, which only the module's subagent-only `xlibrary`
area (the librarian) lists. The main agent has no library tools: a context card
tells it to delegate every library task. Each librarian's agent workspace is its
own desk in the module data directory, guarded by a module shell guard and removed
by the area end hook. Library memory (`memory.json` in the library root) reaches
only librarians, through the module's context provider. Modules can ask whether a
shell job is still active through the read-only `ModuleHostContext.shell_job_active`.
PDF and Word text extraction, and OCR of images and scans, need the optional
`aiix[xlibrary]` extra (OCR also needs the tesseract program); without them those
files are filed with no text and the import result says why. Semantic search is a
pluggable embedder (entry-point group `aiix.xlibrary.embedders`, none built in)
fused with the lexical ranking, and `xlibrary_export` can zip a whole path prefix.
The user-run `aiix-xlibrary export|import` command moves or merges a whole library
as a verified `.xlib` archive. A store reloads its documents when another process
has changed the catalog. See `docs/xlibrary-design.md`.

## 11. Recovery and retention

Startup never scans runtime records or job spools. It reads the **monitor list**,
`<workspace>/monitor/`: one small file per piece of unfinished background work,
`runtime.<runtime_id>.json` for each nonterminal runtime record and
`job.<signature>.json` for each shell job AIIX still owes something. Entries are
written by their owners (the filesystem runtime repository on every record save, the
shell job store on every manifest write it makes) and are created and deleted
atomically, so processes sharing a workspace never rewrite a shared list. An entry
whose work turns out to be settled is dropped when read, so a crash between the two
writes repairs itself. On the first start with a monitor list, each kind is seeded once
from the full store (`.seeded.<kind>`).

Recovery runs during workspace initialization and before any runtime is created:

1. The registry marks every nonterminal runtime record from the previous process
   `lost`, reading only `runtime.*` entries.
2. Reconciliation metadata is written to the relevant sessions.
3. Lost child work is recorded as a deterministic parent transcript update.
4. Stable agent hosts are recreated as fresh idle wrappers; old inference is never
   replayed.
5. `ShellJobManager.prepare_startup` reads the `job.*` entries. Pending notices older
   than `core.shell.notice_expiry_days` are withdrawn (`expired`). An `open` entry
   whose `owner_pid` is gone is unfinished work of an earlier run and is reported as
   `pending_job_recovery`; an entry owned by another live AIIX process is left alone.
6. The frontend asks the user. `recover` restores leases for healthy supervisors,
   settles jobs whose supervisor wrote a final result, and marks the rest `lost`;
   `discard` terminates their process trees, closes them as `cancelled` with any
   notice withdrawn, and deletes their spools. No answer changes nothing.
7. Completion notices are delivered only to sessions a frontend created or resumed in
   this process (on resume, after `info.session.resumed`), never to the others.

Session recovery also marks interrupted direct tool calls, active turns, and pending
tool confirmations explicitly. It does not silently resume a model call or repeat a
side effect.

`RuntimeRetentionManager` performs best-effort cleanup on a background thread. Its
first pass waits `initial_delay_seconds` (default 60) after start, so a launch never
competes with it; cleanup requests during that delay fold into the first pass. It may
delete only terminal runtime records and manifest-classified inactive artifacts in
the flat session or workspace temp roots. Live runtime IDs, active operation paths,
nonterminal/corrupt jobs, and pending completion notifications are protected.
Age/count/byte limits come from `core.runtime.retention`; protected quota excess is
reported in health instead of being force-deleted.

Runtime operations, terminal jobs, and inactive internet artifacts have independent
age/byte policies. `temp_prompt_max_bytes` is a workspace-wide warning threshold.
Each session startup requests `signal.temp.status`; CLI/TUI warn when the threshold
is reached and direct the user to `/temp.cleanup`. That command uses the shared
frontend confirmation contract and, only after approval, deletes every eligible
inactive manifest-classified artifact. Live operation/read/write paths, nonterminal
jobs, pending notifications, corrupt artifacts, and unknown kinds remain protected.

## 12. Cancellation and shutdown

Cancellation is cooperative around model calls and tool-loop checkpoints. A runtime
operation owns its token, and its module can add immediate cancellation behavior.
The shell manager translates cancellation into a durable cancel request that causes
the supervisor to terminate the command process tree.

Run and runtime cancellation enter through the emergency queue. Cancelling one
runtime also cancels operations it sourced and recursively handles child runtimes.
Ordinary process shutdown stops the manager loop but leaves detached supervisors
alive for recovery. Session stop cancels its manifests separately, then stops the
session's runtime ownership tree. `/runtime.cancel` does not accept job signatures;
job cancellation uses `shell_job_cancel`.

TUI unmount sends the emergency `request.orchestrator.terminate` package instead of
only closing the input bus. The orchestrator acknowledges it, exits dispatch, then
cancels and joins every live `RuntimeObject`. Registry shutdown clears all wrapper
references, lifecycle subscribers, queued snapshots, and the notifier thread.
Detached shell jobs remain governed by the ordinary-shutdown recovery contract
because they are manager-owned processes rather than runtimes.

## 13. Frontend responsibilities

`InterfaceProtocol` owns the shared input language:

- plain input becomes a chat request;
- `/...` selects an internal interface command;
- `!…` executes a frontend terminal command;
- `/core.tool_call.*` invokes a backend tool without an agent turn.

It also owns frontend confirmation continuations, the frontend-neutral numbered
interaction contract, session replay projection, runtime watch filtering,
model/secret commands, and debug dumps. The CLI and TUI only supply interaction and
rendering behavior. Command confirmations use the same option contract as backend
tool confirmations.

Agent-authored text (final replies, mid-turn agent messages, subagent messages)
passes through the shared **output formatting layer**
(`aiix_interface/output_format.py`) just before a frontend draws it. The layer is
an ordered pipeline of pure, idempotent `str -> str` steps (`AGENT_TEXT_STEPS`);
its first step folds characters that classic Windows console fonts (Consolas,
Lucida Console) cannot draw, such as U+2011 NON-BREAKING HYPHEN, to ASCII. It is
display-only: transcripts, session records, history dumps, and context dumps keep
the model's original text. Add future presentation adjustments as further steps
there rather than inside one frontend.

Both frontends use one consumer for their inbox. Backend workers, stream readers, and
local interface actions enqueue; only the consumer renders. Startup blocking calls
temporarily drain the inbox before that consumer is started, preventing competing
readers.

### TUI output views

The TUI splits into an app shell and one interchangeable output view. `AiixApp`
(`src/aiix_tui/app.py`) owns the header, composer, inline interactions, status bar,
event inspector, connection worker, and replay driver. The view
(`src/aiix_tui/views/`) is the widget that owns the output panel: it turns every
filtered package and frontend notice into transcript entries, pinned pending
indicators, and in-place status lines, and it keeps the presentation state that
goes with them (progress nesting, live shell jobs and subagents, inferring
runtimes, buffered task flows).

- `InterfaceView` (`views/contract.py`) is the contract the app calls:
  `render_item`, `render_user`/`render_system`/`render_error`, `begin_run`/`end_run`,
  `reset`, `clear`, `reflow`, `activity_status_text`, and the thread-safe
  `conversation_history`. A view reaches back only through `ViewHost`: the
  read-only `client`, `set_run_state`, `refresh_status`, `end_run`,
  `apply_session_update`, and `request_tool_confirmation` (the app owns the picker
  and the replay auto-confirmation rule).
- `BaseView` (`views/base.py`) is the standard presentation described below.
  Engine-specific views subclass it and override only what they restyle.
- `Transcript` (`src/aiix_tui/transcript.py`) is shared plumbing, not style: the
  keyed, pinnable entry store mirrored into the `#transcript` log.
- `ENGINE_VIEWS` in `views/__init__.py` maps an engine name to a view class; an
  unregistered engine gets `BaseView`.

The backend reports a session's engine as `engine` on the `created`
`signal.session.status` payload and on `SessionResumed`; `GatewayClient` exposes it
as `session_engine`. Workspace config (`core.agent.engine`) is only the default for
new sessions, so frontends never infer a session's engine from it. The app composes
`BaseView` first and, once connected, swaps in the engine's view before any session
output renders, including a resumed session's replayed history.

The TUI temporarily replaces its composer with an inline question and numbered
option list. Up/Down moves an explicit arrow, Enter selects, and a number selects the
corresponding option directly. Selecting an option that requires direction restores
the composer under a `Your direction:` label. The CLI renders the same numbered
choices; entering a number resolves the oldest pending tool interaction, and `others`
prompts for one additional line. Multiple asynchronous requests are queued and shown
one at a time.

The TUI inserts one keyed gray `thinking...` transcript entry when a chat turn
starts; the first main-agent content replaces that entry instead of adding a second
line. Its status bar omits transient labels such as `ready` and uses light-blue,
identity-backed counts for active detached work, for example
`1 shell job, 2 subagents`. Model and cumulative usage details remain alongside that
activity summary when available.

A session-scoped `signal.task_flow.updated` snapshot appends or replaces a keyed
entry in the normal transcript. The initial snapshot is buffered until the
`workflow_create` completion signal arrives. The TUI then writes
`run> created workflow: <name>  <workflow_id>` and keeps the sequence immediately
after that identity line. Once present, the task-flow entry is pinned to the end of
the transcript: later processing output is inserted immediately above it, while
new snapshots replace it in place. Successful nodes show `Done` in dark green,
active or review-waiting nodes show blinking orange `Running...`, pending nodes show
`Pending` in light blue, and node names remain white. The create progress line shows
only the workflow title instead of serializing the graph arguments.
Successful `workflow_complete_node` request and completion lines are suppressed
because the task-flow snapshot already shows the transition; failures remain visible.

## 14. Observability and health

When developer activity recording is enabled, `ActivityRecorder` passively records
inbound packages, outbound packages, and observed port sends as JSON Lines. Recording is
bounded, off the hot path, rotated by process-run file count, and redacts common
credential fields. An observer failure never affects delivery.

Runtime lifecycle projection is opt-in through runtime watch commands. Registry
subscribers run on a notifier thread to avoid lock inversion with runtime workers.
`AiixUnit` is a start/stop lifecycle only; units have no health status. The
orchestrator status summary (`request.orchestrator.status` →
`signal.orchestrator.status`, `/orchestrator.status`) is the single health view:

- `status`: `error` when any live runtime or loaded module is in error, else
  `active` when any runtime is handling work, else `idle`;
- `workspace`: the initialized workspace root, empty before
  `request.workspace.init` (the request is answered then too, as an empty `idle`
  summary);
- `runtimes`: every live runtime, including the shared `shell_execution`,
  `internet_access`, and `memory` runtimes, plus ended runtimes whose records retention has not
  deleted yet, as `RuntimeState` with summary status;
- `modules`: each loaded module as `idle` or `error` with its message;
- `scheduler`: runtime, operation, and shell-job leases and waiting admissions;
- `retention_errors`: errors from the last retention pass.

## 15. Important invariants

The implementation relies on these rules:

- The orchestrator is the sole owner of routing, runtime creation, and frontend
  publication.
- The orchestrator's inbound priority queue carries only `PortPackage` objects;
  outbound delivery uses interface ports.
- Runtime work packages travel through ports; `RuntimeRouter` is for control and
  signed result delivery.
- Every addressed receiver owns a public nested `PortDataType` enum, and port
  admission rejects data types outside that receiver's enum.
- A send acknowledges mailbox admission, never work completion.
- Every open request belongs to the runtime waiting for it.
- Agent runtimes advertise area-filtered tools and execute them only through the
  definition-selected orchestrator-owned shared runtime.
- The orchestrator owns the shared shell execution runtime. A job is manager-owned
  durable work identified only by its signature; `session_id` scopes access/routing.
- Internet tools are subagent-only, re-authorized at runtime admission, and their raw
  results and child work events are never published to frontends.
- Durable runtime status describes executor lifecycle, not work success or failure.
- Subagent inference is never replayed after a crash.
- Startup reads only the monitor list. Earlier unfinished jobs are recovered or
  discarded only on the user's answer, and are reattached only when their
  supervisor and heartbeat prove they survived.
- Job completion notices reach only sessions a frontend opened in this process.
- Provider translation stays behind model adapters; runtime code consumes canonical
  inference structures.
- Raw secrets never enter normal storage or observability output.
- Feature modules declare contributions through `ModuleRegistrar`; the orchestrator
  remains the only authority that creates and publishes their runtime wrappers.
- Disabled modules are not imported, external modules cannot shadow official IDs,
  and module tool/runtime names are module-namespaced.
- Persistence goes through repository interfaces, and session read-modify-write is
  serialized across agents.
- Retention never deletes a live/protected runtime or artifact.

Topic-mode sessions add:

- Exactly one ACTIVE topic per session; only its final segment is open.
- Segments are ordered, non-overlapping views. A message's membership can change
  (rollback salvage); the message itself never does.
- Transitions occur only at turn tops or committed tool boundaries, so every topic
  thread is a valid provider conversation.
- Classification and summarization failures degrade to CONTINUE or a stale summary.
  The topic layer never fails a turn plain `AgentRuntime` would complete.
- Every transition is recorded in the decision log before the turn ends.
- Folding is lossless: archival removes index visibility, never content.
- An oversized topic is subdivided at whole-turn boundaries into a parent that keeps
  its identity, summary, and edges, plus subtopic children. It is never truncated or
  compacted.

## 16. Code map

| Concern | Primary implementation |
| --- | --- |
| Composition | `src/aiix/bootstrap.py` |
| Frontend workflow package contract | `src/aiix/orchestration/ports.py`, `src/aiix/orchestration/event_contract.py` |
| Inbound scheduling | `src/aiix/orchestration/event_bus.py` |
| Addressed conduit | `src/aiix/orchestration/ports.py` |
| Dispatch and ownership | `src/aiix/orchestration/orchestrator.py` |
| Turn adapter and frontend package sink | `src/aiix/orchestration/agent_turn.py`, `event_sink.py` |
| Session rules | `src/aiix/orchestration/session_service.py` |
| Runtime wrapper and registry | `src/aiix/runtime/runtime_object.py`, `runtime_registry.py` |
| Admission and request graph | `src/aiix/runtime/runtime_scheduler.py`, `runtime_request.py` |
| Runtime control/results | `src/aiix/runtime/runtime_router.py` |
| Agent loop | `src/aiix/runtime/agent.py` |
| Topic context frame | `src/aiix/domain/topics.py`, `src/aiix/orchestration/topic_service.py` |
| Topic engine and stages | `src/aiix/runtime/topic_agent.py`, `topic_classifier.py`, `topic_context.py`, `topic_tools.py`, `topic_replay.py` |
| Context snapshot | `src/aiix/runtime/agentic_context_engineering.py`, `src/aiix/domain/context_snapshot.py`, `src/aiix/domain/context_graph.py`, `src/aiix/domain/inference.py` |
| Model routing | `src/aiix/runtime/model_gateway.py`, `anthropic_gateway.py` |
| Tools | `src/aiix/runtime/tool_registry.py`, `tool_gateway.py`, `tool_policy.py` |
| Feature modules | `src/aiix/modules/`, official modules in `src/modules/`, `docs/modules.md` |
| Delegation | `src/aiix/runtime/delegate_tool.py`, `subagent.py` |
| Shell/jobs | `src/aiix/runtime/shell_execution.py`, `shell_job_store.py`, `shell_job_runner.py` |
| Persistence | `src/aiix/domain/models.py`, `src/aiix/storage/base.py`, `filesystem.py` |
| Recovery/retention | `src/aiix/bootstrap.py`, `runtime_registry.py`, `runtime_retention.py` |
| Shared frontend protocol | `src/aiix_interface/protocol.py`, `gateway_client.py`, `commands.py` |
| Output formatting layer | `src/aiix_interface/output_format.py` |
| Deterministic workflow replay | `src/aiix_test/mock_agent.py`, `replay_producer.py`, `replay_runner.py`; cases in `tests/replays/` |
| Frontends | `src/aiix_cli/`, `src/aiix_tui/` |

## 17. Deterministic local-workflow replay

The test-support package is imported as `aiix_test`. Its executable package uses
that name instead of `test` because Python already reserves `test` for its standard
library suite; checked-in repository cases live under `tests/replays/`.

`ReplayProducer` converts one durable session JSON file into a versioned
`mock_replay_session` JSON script. The script deliberately separates:

- `actions`: ordered frontend inputs (`message` and interface-originated
  `direct_tool` calls), each with the cumulative main-agent response checkpoint that
  must be reached before the next action;
- `actors`: one response queue for the main agent and one for each recorded child
  agent. Every response preserves its exact message plus the names, arguments, and
  signatures of its tool calls;
- `session`: the behavior configuration used to create the isolated replay session;
- `context_graph`: for a topic-mode recording, the main agent's context graph and its
  decision log. Because
  every stage-1 outcome was persisted when it happened, replay reads the transitions
  back instead of re-running classification, and `MockAgent.complete_for_session`
  answers the `internal/topic_*` stages from that section alone. An internal call the
  recording does not cover is refused rather than answered with a fabricated payload;
- `runtime`: shell policy, scheduler settings, and module activation/settings copied
  from the `config.json` adjacent to a canonical session file;
- `source`: diagnostic identity and the original agent workspace.

`MockAgent` is a provider-neutral scripted model gateway. A JSON response containing
only `message` returns that message verbatim. A response containing `tool_calls`
returns real `RequestedToolCall` values to `AgentRuntime`; the ordinary addressed
tool path, policy, `ShellExecutionRuntime`, subagent runtime, and persistence then do
the work. The mock never fabricates a tool result. Scripted calls carry their
recorded execution signatures so detached-job references remain stable throughout
the replay. The producer annotates calls with the approval or rejection inferred
from their durable tool result, and the runner repeats that decision whenever the
recorded shell policy asks. Child runtimes bind to actor scripts by profile and their
initial task;
repeated identical delegations consume matching actors in creation order.

`ReplayRunner` creates a fresh AIIX data workspace, restores the recorded module
configuration, composes the normal in-process orchestrator with `MockAgent`, feeds
the recorded actions through `GatewayClient`, and admits model responses only at
the script checkpoints. A checkpoint ending in a no-tool response must fully close
before the next action is sent, while a tool-call checkpoint remains available for
deterministic mid-turn input. Workflow and node-attempt identifiers are rebound from
the live canonical context because replay execution creates fresh durable IDs. These
rules make a
recorded mid-turn user message deterministic: it reaches the runtime before a model
response that originally observed it can be consumed. By default, tool execution
uses the source session's agent workspace; callers can pass `agent_workspace` to
redirect it to an isolated checkout or temporary directory. A successful run
requires every scripted response to be consumed and every frontend request to close.

From the TUI, `/debug.make_replay <test_name>` snapshots the active durable session
to `<AIIX_HOME>/replays/<test_name>.json`, normally
`~/.aiix/replays/<test_name>.json`. The command is registered in the shared
interface protocol and is consequently also available in the CLI. Test names are
restricted to letters, numbers, dot, underscore, and hyphen. Set
`AIIX_REPLAY_CASES_DIR` to redirect output for CI or disposable runs.

`aiix --replay <path_to_replay_file>` runs that script automatically in the Textual
TUI. Startup composes the ordinary orchestrator with the replay's `MockAgent`, uses
an isolated temporary AIIX data workspace configured with the recorded shell policy
and scheduler limits, and executes tools in the source agent workspace named by the
artifact. The TUI's existing connection worker remains the sole inbox consumer: it
renders each mimicked input and ordinary workflow package while applying recorded
tool-confirmation decisions before the renderer would open the inline picker. A
hand-authored call with `confirmation: manual` is the deliberate exception: the TUI
leaves the confirmation pending, opens the ordinary inline picker, and waits for the
user before continuing the scripted responses. Non-visual `ReplayRunner.run()`
rejects these manual cases instead of waiting for input that cannot arrive. `--replay` and
`--load` are mutually exclusive. After all actor queues and frontend requests close,
the completed transcript remains open read-only with `Replay finished. Press Q to
exit.` in the composer. `Q` exits only in that completed replay state, and the
temporary data workspace is removed during shutdown. The status bar labels the
active model as `MOCK`; the recorded source model remains internal session context
and is not presented as the model executing the replay.

## 18. Verification map

The repository uses executable assertion scripts rather than a single pytest suite.
The most architecture-relevant checks are:

- ports and interface addressing: `scripts/test_ports.py`;
- workflow package and interface lifecycle: `scripts/test_interface_input.py`;
- runtime wrapper/request graph: `scripts/test_runtime_object.py`;
- runtime routing and frontend control: `scripts/test_runtime_router.py`,
  `scripts/test_runtime_frontend.py`;
- scheduler and retention: `scripts/test_runtime_scheduler.py`,
  `scripts/test_runtime_retention.py`;
- recovery: `scripts/test_runtime_recovery.py`,
  `scripts/test_runtime_recovery_metadata.py`;
- tool inversion and confirmations: `scripts/test_core_tool_arguments.py`,
  `scripts/test_tool_confirmation.py`, `scripts/test_user_interaction.py`;
- subagent isolation/lifecycle: `scripts/test_subagent_context.py`,
  `scripts/test_subagent_runtime.py`, `scripts/test_subagent_yield.py`,
  `scripts/test_multi_agent_session.py`;
- monitor list, startup job recovery question, and notice delivery:
  `scripts/test_job_monitor.py`;
- shell durability and asynchronous input: `scripts/test_shell_jobs.py`,
  `scripts/test_async_runtime_inputs.py`;
- model adapters: `scripts/test_openai_gateways.py`,
  `scripts/test_anthropic_gateway.py`, `scripts/test_model_selection.py`;
- frontend behavior: `scripts/test_cli_mock_stream.py`,
  `scripts/test_cli_interrupt.py`, `scripts/test_tui_interface.py`,
  `scripts/test_replay_user_interaction.py`;
- replay production and real orchestrator consumption:
  `scripts/test_replay_module.py`;
- feature module discovery, contributions, runtimes, and installation:
  `scripts/test_module_system.py`;
- official workflow graph, persistence, context, tools, and serial driver:
  `scripts/test_workflow_module.py`;
- topic frame at rest, membership, transitions, and crash-window repair:
  `scripts/test_topic_state.py`;
- topic engine selection, classification, thread filtering, and frame blocks:
  `scripts/test_topic_runtime.py`;
- topic tools, the mid-turn frame rebuild, and use-attribution:
  `scripts/test_topic_tools.py`;
- oversize subdivision triggers, partitions, recursion, and partition replay:
  `scripts/test_topic_subdivide.py`;
- the worked example end to end (pivot, return with results, correction rollback):
  `scripts/test_topic_rollback.py`;
- curation sweep, candidate-memory promotion, and topic replay determinism:
  `scripts/test_topic_curation.py`;
- agent-runtime context dumps, canonical and provider-facing:
  `scripts/test_agent_context_dump.py`;
- concurrency smoke pass: `scripts/smoke_concurrency.py`.
