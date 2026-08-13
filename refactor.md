# Runtime Object Refactor Design

## Status

This document is the target design and hard-cutover map. Each implemented slice
updates all callers and deletes the superseded path; AIIX does not retain legacy
schema, adapter, import, launcher, or runtime-routing compatibility.

Implemented in the first slice:

- minimal lifecycle-only `RuntimeRecord` persistence with strict schema-v7 loading;
- orchestrator-owned `RuntimeRegistry` and reusable `RuntimeObject` supervision;
- one session-lifetime main Agent Runtime and Standby Tool Runtime;
- signed transient tool-operation routing keyed by
  `(source_runtime_id, signature)` with no result stored in `RuntimeRecord`;
- runtime-owned signed response waiting and delivery, with the former global
  waiter registry and `exec_id` removed;
- one caller-owned tool signature shared by model positions, runtime requests,
  lifecycle events, streams, and delegation correlation, with the redundant
  orchestration tool-call identifier removed;
- one runtime identity for each agent transcript/config record and its executor,
  with the separate agent identifier removed under strict session schema v7;
- runtime-owned agent engines created per session Agent Runtime and per one-shot
  Subagent Runtime, with the application-level shared engine tuple removed;
- `RunRecord` and `RunService` deleted; active turn lifecycle now belongs only to
  the session's Agent RuntimeObject;
- immediate runtime status snapshots, wrapper-owned cancellation and instruction
  queues, and safe-checkpoint application of a second user message;
- a typed orchestrator-owned `RuntimeRouter` for session-scoped status, cancel,
  instruction, and signed-result messages, including durable status lookup after
  a terminal live object is removed;
- startup reconciliation that marks orphaned nonterminal in-process records
  `lost`, records bounded session/agent recovery metadata, and recreates eligible
  main-agent and Standby Tool hosts as fresh `idle` wrappers before workspace
  admission;
- child Job Runtimes for every shell command, backed by an atomic
  `temp/jobs/<runtime_id>` spool and independent supervisor process; foreground
  calls wait/stream through the same path, while detached calls survive clean
  shutdown, reattach on restart, and expose status/wait/read/cancel tools;
- exclusive-by-default tool concurrency plus independent group dispatch;
- a runtime-owned transient request controller for dependency ordering and local
  failure propagation;
- one-shot Subagent Runtimes with signed parent correlation, terminal lifecycle
  persistence, live-registry cleanup, and cancellation propagation; and
- typed, session-scoped frontend runtime list/status/cancel/instruction commands
  plus opt-in lifecycle observers shared by CLI and TUI; and
- operation artifacts under the workspace `temp/operations` directory (the
  normal workspace is `~/.aiix`, so this resolves to `~/.aiix/temp/operations`).

Durable detached-job completion notification, resource scheduling, bounded
RuntimeObject mailboxes, terminal-record retention, and reserved-temp disk quotas
are implemented. Old paths were deleted in the same slice that installed each
replacement.

Runtime workers, agent engines, signed response waiting, tool operations,
delegated agents, durable jobs, recovery milestones, and confirmation waits now
use the common runtime/orchestrator boundaries. The refactor roadmap is complete.

## Goals

- Represent every independently executing unit as a runtime with a stable
  `runtime_id`.
- Register the main agent runtime for a session and route normal user input to it.
- Keep a persistent Standby Tool Runtime ready to execute signed agent-facing tool
  calls; create child runtimes only for delegated agents and independently
  continuing jobs.
- Allow independent runtimes to execute concurrently within explicit safety and
  capacity limits.
- Route runtime-to-runtime requests and replies through the orchestrator rather
  than passing mutable Python objects between runtimes.
- Let a runtime query, wait for, cancel, or send an instruction to another runtime
  by ID.
- Preserve terminal status after a live runtime object has been removed from
  memory; deliver execution results as events rather than storing them in the
  runtime record.
- Make cancellation, crash detection, progress, and recovery uniform across agent,
  subagent, tool, and shell-job execution.
- Keep provider-specific model translation, tool implementations, and frontend
  rendering outside the runtime-control abstraction.

## Non-goals

- This does not turn AIIX into a distributed system in the first version.
- This does not make every tool safe to run concurrently.
- This does not make an in-process Python thread survive an AIIX process crash.
- This does not allow runtimes to directly mutate each other's Python state.
- This does not remove the current frontend `EventBus` contract in one large
  rewrite.
- This does not automatically resume a partially completed model inference after
  a crash.

## Important Terminology

The proposed phrase "runtimes should be mutually mutable" should be interpreted as
"runtimes are independently addressable and can request state-changing actions on
one another." Direct shared mutation would create data races, hidden dependencies,
and deadlocks.

The safe rule is:

> A runtime owns its local mutable state. Another runtime may affect it only by
> sending a typed command through the orchestrator. The target runtime or runtime
> registry validates and applies that command.

The target control plane needs only two identifiers:

- **Runtime ID (`runtime_id`)** identifies the participant or execution object to
  which a message is routed. Agent, subagent, tool, and job instances all use the
  same kind of ID.
- **Signature (`signature`)** is generated by a runtime when it makes a request.
  The response carries the same signature, allowing the requesting runtime to
  match the response to its local pending operation.

A signature is unique only inside the runtime that created it. The globally
unambiguous correlation key is therefore `(requesting_runtime_id, signature)`.
The signature is an opaque value to the orchestrator; the orchestrator routes it
but does not interpret the agent's conversation state.

Example:

```text
runtime_agent -- tool request(signature=sig_17) --> orchestrator
orchestrator  -- route --------------------------> standby_tool_runtime
standby_tool_runtime -- result(signature=sig_17) -> orchestrator
orchestrator  -- route --------------------------> runtime_agent
```

The agent runtime keeps `sig_17 -> pending tool call/conversation position` in its
own state. The Standby Tool Runtime treats the call as one operation and echoes
the signature in its response. If that tool operation creates a subagent or job,
the Standby Tool Runtime generates a different signature in its own namespace and
maps the child response back to the originating agent operation.

Signature rules:

- A runtime must not reuse a signature during its lifetime; this prevents a late
  response from being matched to a newer request.
- A requester generates the signature before sending any runtime request.
- A newly created child runtime stores its creation signature together with
  `parent_runtime_id`. A request sent to an existing standby runtime does not
  change that runtime's record.
- Progress, success, failure, and cancellation for that child echo the same
  signature to the parent.
- A request sent to an already existing runtime also uses a fresh signature from
  the requester; it does not change the target runtime's creation signature.
- Runtime status lookup uses `runtime_id`; signature lookup is for request/response
  correlation, not runtime discovery.

Where a provider requires a tool-call ID, the model adapter translates the
runtime signature at the provider boundary; that wire field is not an internal
routing identity.

## Current Architecture Assessment

### What already aligns

- `Orchestrator._handle_run_message` validates input and moves slow work to a
  worker thread.
- `Orchestrator._handle_tool_exec` moves each tool execution to its own thread.
- `RuntimeToolGateway` routes an agent's signed tool request through the orchestrator
  and waits through the requesting runtime's controller.
- `runtime_id`, `session_id`, `request_id`, and caller-owned signatures provide
  the required correlation data without parallel agent/run/tool identifiers.
- `CancellationToken` already propagates stop requests into the agent loop and a
  live shell process.
- `AgentRecord` and session storage provide durable isolated transcripts and
  compact conversation outcome summaries.
- `SubagentService` already creates a separate durable agent record and runs the
  same model/tool loop with isolated context.
- The `EventBus` queues are thread-safe and the orchestrator dispatch loop remains
  responsive while worker threads execute.

### What does not align yet

- Tool operations are supervised inside the Standby Tool Runtime but do not yet
  expose generic progress/status control events to other runtimes or frontends.
- A subagent is a one-shot RuntimeObject, but generic status/wait/cancel messages
  have not yet been added to the event control plane.
- Runtime-to-runtime messages other than `request.tool.exec` do not exist.
- The current `Event` envelope has frontend/run correlation but no generic source
  and target runtime IDs or caller-owned signature.
- Tool definitions declare a concurrency class but do not yet declare resource
  locks, detach support, or execution limits.
- Agent tool-call operational state is not durable. The assistant tool-call and
  tool-result messages are persisted only after the whole group finishes.
- Crash reconciliation and generic querying of operation-level progress are not
  implemented yet.

## Proposed Architecture

```text
Frontend request
    |
    v
Orchestrator / RuntimeRouter
    |
    +--> RuntimeRegistry ----> RuntimeRepository
    |       |                       durable lifecycle records
    |       +--> active RuntimeObject wrappers
    |
    +--> Scheduler / resource admission
    |
    +--> target RuntimeObject mailbox
            |
            +--> wrapped AgentModule
            +--> wrapped StandbyToolModule
            +--> wrapped SubagentModule
            +--> wrapped ShellJobModule
```

The orchestrator owns every `RuntimeObject` for its lifetime through the
`RuntimeRegistry`. Ownership means the orchestrator creates/registers it, routes
messages to it, includes it in session/application shutdown, and decides when its
terminal wrapper can be released. A `parent_runtime_id` expresses a logical
request relationship, not ownership.

The orchestrator does not implement a runtime's internal control behavior. Each
owned `RuntimeObject` supervises its own workers, status, mailbox, cancellation,
and dependencies. The orchestrator's resource scheduler applies global admission
limits without inspecting dependency semantics. Storage owns durable lifecycle
history. The frontend sees selected lifecycle and progress events projected from
the internal runtime system.

## Core Types

### `RuntimeRecord`

`RuntimeRecord` is serializable domain state. It must never contain a Python
thread, process handle, open file, queue, lock, cancellation token, event sink, or
callable.

Keep the shared record deliberately small. Runtime-kind-specific state belongs to
the concrete runtime or its own artifact/state store, not this record.

Recommended fields:

```python
@dataclass(slots=True)
class RuntimeRecord:
    runtime_id: str
    runtime_kind: str
    session_id: str
    parent_runtime_id: str | None
    signature: str | None
    status: str
    created_at: str
    updated_at: str
```

`parent_runtime_id` and `signature` are null for a root runtime such as the main
agent. For a child, `signature` is the value supplied by the parent when it asked
the orchestrator to create that child.

`updated_at` records every lifecycle update. There is no separate `started_at`,
`finished_at`, or heartbeat field in the first version. Whether the runtime is
finished is determined entirely from `status`.

The record intentionally stores neither results nor errors. When the wrapped
module finishes, its `RuntimeObject` updates the record's status and `updated_at`,
then sends a terminal response through the orchestrator to `parent_runtime_id`
with the stored signature.

A persistent runtime can send an operation response without finishing. For
example, the Standby Tool Runtime returns a shell result under the agent's
signature, removes that operation from its transient map, and returns to `idle`
when no other operations remain. Its record never becomes `succeeded` merely
because one tool call succeeded.

If optimistic concurrency, heartbeat recovery, or execution modes become
necessary, they should be introduced by the feature that uses them, not preloaded
into the base record.

### `RuntimeObject`

`RuntimeObject` is a reusable execution wrapper around an actual domain module.
Agent, subagent, tool, and job code should not each reimplement threading,
lifecycle, cancellation, mailbox, supervision, or dependency control.

```python
class RuntimeObject:
    record: RuntimeRecord
    module: RuntimeModule

    def start(self, payload: RuntimePayload | None = None) -> None: ...
    def deliver(self, message: RuntimeMessage) -> None: ...
    def start_operation(self, key: RuntimeOperationKey, operation: RuntimeOperation) -> None: ...
    def schedule_request(self, request: RuntimeRequest) -> None: ...
    def cancel_operation(self, key: RuntimeOperationKey, reason: str) -> None: ...
    def cancel_request(self, signature: str) -> None: ...
    def request_cancel(self, reason: str) -> None: ...
    def check_status(self) -> RuntimeSnapshot: ...
    def is_alive(self) -> bool: ...
    def wait(self, timeout: float | None = None) -> bool: ...
```

The wrapper owns:

- the minimal `RuntimeRecord` and validated status transitions;
- the supervisor/mailbox worker and any bounded operation workers;
- a thread-safe inbound mailbox;
- cooperative cancellation and worker liveness checks;
- exception capture and conversion to a terminal error response;
- the local request/dependency controller;
- pending signed responses and wait events;
- progress and terminal response emission through the runtime router;
- cleanup and notification when the wrapped module becomes terminal.

`start` creates or wakes the wrapper-owned supervisor and returns promptly. It
must never block the orchestrator dispatch loop. `deliver` is thread-safe: the
orchestrator uses it to place instructions, child progress, and signed responses
into the wrapper's mailbox. The wrapper consumes infrastructure messages itself
and forwards domain messages to the wrapped module.

`start_operation` is used by persistent modules such as the Standby Tool Module.
It creates a separately supervised operation worker without creating another
`RuntimeObject`. The wrapper tracks that worker, cancellation token, and transient
status by `RuntimeOperationKey`, which for tool calls is
`(source_runtime_id, signature)`. An operation exception completes only that
operation; an exception in the main supervisor may fail the whole runtime.

The wrapper validates and updates its own lifecycle state. Persistence is reached
through an injected runtime-state callback/repository; the orchestrator does not
decide status transitions. `check_status` combines the record status with a live
worker check so the wrapper can detect an unexpectedly exited worker and move to
`lost` or `failed`.

`schedule_request` adds work to the runtime's own request controller. That
controller uses dependency declarations supplied by the wrapped module and the
responses already delivered to the wrapper. It submits a child-creation message
through the orchestrator only when the request is ready.

Python threads cannot be forcibly stopped safely. `request_cancel` sets the
cancellation token and wakes the mailbox; the wrapped module must honor
checkpoints. A process-owning module such as shell may additionally terminate its
subprocess tree through a module cancellation hook.

### `RuntimeModule`

The wrapped module contains domain behavior only:

```python
class RuntimeModule(Protocol):
    def run(self, context: RuntimeContext, payload: RuntimePayload | None) -> object: ...
    def handle(self, context: RuntimeContext, message: RuntimeMessage) -> None: ...
    def cancel(self, context: RuntimeContext, reason: str) -> None: ...
```

`RuntimeContext` is the module's controlled access to wrapper services: status
checkpoints, cancellation checks, progress emission, bounded operation submission,
request planning, signed response waiting, and artifact paths. It does not expose
worker thread objects, registry internals, or another runtime object.

A one-shot subagent or job module may return from `run` and become terminal. A
long-lived agent or Standby Tool Module handles multiple mailbox messages while
its wrapper alternates between `idle`, `running`, and `waiting`. The runtime
factory configures this lifetime behavior when it constructs the wrapper; it does
not require another `RuntimeRecord` field.

### Immediate status versus safe-checkpoint instructions

`RuntimeObject.check_status()` must be callable at any time. It reads wrapper-owned
state under a lock and checks worker liveness; it does not wait for the wrapped
module's model call, tool handler, or mailbox loop. Status requests therefore stay
responsive even when domain work is blocked in provider I/O or a subprocess wait.

Instructions have two phases:

1. **Accept:** the wrapper records and acknowledges the instruction immediately.
2. **Apply:** the wrapped module consumes it at a state-safe checkpoint unless it
   is an infrastructure control that can be applied immediately.

The distinction prevents concurrent mutation of conversation and provider state.
For example, if the agent has already sent a model request, a new user message
cannot be inserted into the request that is currently in flight. Applying it from
another thread could also cause the returned assistant message to be stored
against a different context than the model actually saw.

Agent safe checkpoints are:

- before constructing/sending a model request;
- after a model response returns and before dispatching tool operations;
- after a tool-operation group settles and before the next model request;
- before committing/emitting a final response.

Typical use cases are a user adding "do not modify config files," changing a
destination directory, or providing a missing constraint while the agent is
working. The instruction is accepted immediately, then influences the next action
that has not already begun. If the agent has already entered an incompatible
action, policy can cancel that action and reevaluate at the next checkpoint.

Some controls bypass domain checkpoints:

- status is an immediate wrapper snapshot;
- cancellation sets the token immediately and wakes the worker/mailbox;
- a shell operation's cancellation hook may terminate its subprocess tree
  immediately;
- progress/output continues to stream independently;
- an ordinary conversational instruction is queued and never mutates an in-flight
  provider request.

The status snapshot should expose at least the runtime lifecycle status, worker
liveness, active-operation count, and pending-instruction count. It should not
attempt to provide the module's result.

### `RuntimeRequestController`

Every runtime that can create or contact other runtimes owns a local request
controller. It maintains ephemeral state such as:

```python
@dataclass(slots=True)
class RuntimeRequest:
    signature: str
    payload: RuntimePayload
    target_runtime_id: str | None = None
    create_runtime_kind: str | None = None
    depends_on: tuple[str, ...] = ()

@dataclass(slots=True)
class RuntimeRequestState:
    request: RuntimeRequest
    status: str  # planned, dispatched, succeeded, failed, cancelled
    response: RuntimePayload | None = None
```

This state belongs to the requesting `RuntimeObject`; it is not added to
`RuntimeRecord`. A runtime may use a richer request type internally when a
dependency needs domain-specific conditions or when A's payload must be built
from B's response.

Exactly one destination is set: `target_runtime_id` sends work to an existing
runtime such as the Standby Tool Runtime; `create_runtime_kind` asks the
orchestrator to create a child runtime such as a subagent or detached job.

### `RuntimeRegistry`

The registry is deliberately smaller because live control belongs to each
`RuntimeObject`. It is responsible for:

- allocating IDs;
- registering the wrapper and its record before execution starts;
- indexing active objects by `runtime_id`;
- resolving a query to an active object's `check_status` or a stored terminal
  record;
- locating descendants by `parent_runtime_id` for tree cancellation;
- persisting record updates reported by runtime objects;
- removing terminal objects after their wrapper-owned worker is cleaned up.

It is the sole live-runtime index. A future process module plugs into the same
wrapper without moving thread/process supervision into the orchestrator.

### `RuntimeFactory`

The current bootstrap statically builds one main `AgentRuntime` and one subagent
`AgentRuntime`. Instead, a factory builds a domain module and wraps it in the
standard `RuntimeObject`:

```python
factory.wrap(AgentModule(...), session_id, runtime_kind="agent")
factory.wrap(StandbyToolModule(...), session_id, runtime_kind="standby_tool")
factory.wrap(ShellJobModule(...), parent_runtime_id=..., signature=...)
```

Model gateways, prompt collections, storage, and tool definitions remain shared
services. Generic execution state belongs to `RuntimeObject`; domain state belongs
to its wrapped module.

## Runtime Kinds

### Agent host runtime

The user's main-agent concept is best represented as a long-lived
`AgentHostRuntime`:

- created when a session is created or lazily when it is first resumed;
- stored as `SessionRecord.main_runtime_id`; its `runtime_id` is also the durable
  identity used to locate its configuration, transcript, and children;
- created for the session lifetime and stopped only when that session or the
  orchestrator stops;
- addressable while idle or running;
- owns a mailbox and accepts `agent.submit_message` commands;
- permits one active model inference/turn state machine at a time;
- treats a second user message as an instruction for the same active agent
  runtime instead of returning `busy`;
- uses the submitted message signature to correlate lifecycle events and the final
  response for that turn;
- sends signed tool requests to the session's Standby Tool Runtime when the model
  requests tools.

The host is durable identity and routing state, not a permanently occupied worker
thread. Its `RuntimeObject` may let the worker exit while idle and create/wake a
new supervised worker when an admitted mailbox command requires it.

An instruction is acknowledged and placed in the runtime mailbox immediately.
The wrapper may apply control instructions such as status or cancellation at once;
the agent module incorporates conversation/domain instructions at its next safe
checkpoint. Multiple pending instructions retain arrival order.

This separation avoids equating "agent exists" with "a thread must run forever."

### Subagent runtime

A subagent uses the same `RuntimeObject` wrapper around an agent module configured
with a different profile, parent runtime, and lifecycle policy:

- `runtime_id` is both its durable agent identity and routing address;
- `parent_runtime_id` points to the runtime that created it, normally the Standby
  Tool Runtime executing a delegation operation;
- `signature` connects its completion to the exact delegation request made by its
  parent;
- it is one-shot and terminates after its delegated task.

This matches current behavior. The information needed to recreate a specialist is
already retained in the session, so keeping an idle subagent runtime provides no
necessary capability. Keep `SubagentService` responsible for
profile/config/result parsing, but have it ask the runtime factory/registry to
create and await a one-shot subagent runtime rather than calling a shared
`AgentRuntime` synchronously.

### Standby Tool Runtime

Each session has one long-lived `RuntimeObject` wrapping a `StandbyToolModule`.
It is created with the session or rehydrated on resume and stored as
`SessionRecord.tool_runtime_id`. Like the main agent runtime, it remains registered
and addressable while idle. Completing a tool call does not terminate it.

Its default operation working directory and artifact root is the integrated AIIX
workspace's `temp` directory, normally `.aiix/temp`. Each operation should receive
an isolated child directory such as:

```text
.aiix/temp/operations/<source_runtime_id>/<signature>/
```

An explicit, policy-approved tool `working_directory` may override the execution
directory when repository or user files are the intended target, but transient
logs, captures, and supervisor files still default to `.aiix/temp`.

Its responsibility is to accept agent-facing `tool.execute` messages and execute
them immediately subject to its local safety and concurrency rules:

- tool lookup and argument validation;
- caller capability and approval checks;
- one supervised operation per `(source_runtime_id, signature)`;
- bounded parallel operation workers owned by the `RuntimeObject`;
- tool-specific resource locks and concurrency policies;
- streamed progress routed under the originating signature;
- result normalization and error capture;
- per-operation cancellation;
- optional creation of a delegated-agent or detached-job runtime.

The lifecycle is persistent:

```text
created -> starting -> idle
idle -> running       when at least one tool operation is active
running -> idle       when the active-operation count returns to zero
idle/running -> cancelling -> cancelled   only on an explicit stop request
idle/running -> failed/lost               only if the standby runtime itself fails
```

A handler exception fails only that signed operation. The Standby Tool Runtime
catches it, dispatches `runtime.error` to the requesting agent, removes the
operation from its active map, and remains available for later calls. It becomes
terminal only when its own supervisor fails or it receives an explicit session,
application, or runtime stop request.

The requesting agent generates a signature for each tool request and sends it to
the known `tool_runtime_id`. No short-lived tool runtime or tool `RuntimeRecord` is
created. Progress and the terminal result return from the Standby Tool Runtime to
the source agent with the same signature.

Because different agents may generate the same signature value, the Standby Tool
Runtime indexes active operations by `(source_runtime_id, signature)`. It rejects
a duplicate pair while the earlier operation is still active. The wrapper's
request controller uses a separate signature namespace for child runtimes created
on behalf of a tool operation.

If a model-provider protocol requires a tool-call identifier, the canonical
inference layer may use the same signature or an adapter-local translation. That
provider field does not become a second orchestrator routing identity.

### Process/job runtime

The durable shell design in `thoughts.md` becomes a specialized child runtime:

- foreground shell: the Standby Tool Runtime executes and supervises the shell
  operation until it returns one result; no Job Runtime is created;
- detached shell: the Standby Tool Runtime creates a `ShellJobRuntime`, returns
  the job runtime ID to the agent, and remains available for more calls;
- status/read/wait/cancel operations become normal runtime commands or thin shell
  tool facades over them;
- process manifest, output files, PID identity, heartbeat, and recovery stay under
  `.aiix/temp/jobs` as proposed in `thoughts.md`.

Only independently continuing work needs a Job Runtime. Ordinary shell and
pure-Python calls execute as signed operations inside the Standby Tool Runtime.

## Lifecycle State Machine

Use one shared lifecycle vocabulary with kind-specific substates in `progress`:

```text
created -> queued -> starting -> running
                              -> waiting
                              -> blocked
                              -> cancelling

running/waiting/blocked/cancelling
    -> succeeded | failed | cancelled | lost
```

For persistent agent and Standby Tool Runtimes, successful work returns the
runtime to `idle` instead of `succeeded`:

```text
idle -> running -> waiting -> running -> idle
idle/running/waiting -> cancelling -> cancelled   only on explicit stop
idle/running/waiting -> failed | lost             supervisor failure
```

`succeeded` is a terminal state for one-shot child runtimes such as a completed
subagent task or detached job, not for each request handled by a persistent
runtime.

`idle` is valid for a long-lived agent host between turns. `waiting` means the
runtime is healthy but awaiting a child result or external response. `blocked`
means a created runtime has not started because it is awaiting approval or
orchestrator resource admission. A request waiting on a dependency inside its
parent is only a local request plan; it is not yet a runtime and therefore has no
`RuntimeRecord` status. `lost` means the recorded execution was active but no
trustworthy executor can be found after recovery.

Rules:

- Registration persists `created` before work is scheduled.
- State transitions are validated centrally.
- Terminal transitions are exactly-once and idempotent.
- A terminal runtime cannot return to an active state; a retry gets a new
  `runtime_id` but can return under the original parent signature when it is still
  the same logical request.
- Runtime completion returns control to the wrapper. The `RuntimeObject` records
  terminal status before emitting the response through the orchestrator and
  waking its transient local waiters.
- Active-object removal happens after terminal state is durable and the
  wrapper-owned worker has exited.

## Runtime Messaging

### Keep internal and frontend contracts distinct

The current `EventBus` is both an internal input seam and the frontend output
contract. Extending every internal control message into a frontend-visible
`EventType` would couple runtime scheduling to rendering and wire compatibility.

Recommended design:

- keep `EventBus` for frontend/orchestrator requests and frontend projections;
- use the typed in-process `RuntimeRouter` owned by the orchestrator for runtime
  commands and replies; add a queue-backed notification channel when progress
  subscriptions require asynchronous fan-out;
- have the orchestrator bridge selected runtime events to the existing frontend
  output events;
- preserve the option for a future wire adapter without making the frontend know
  the internal actor protocol.

This is still "through the orchestrator": runtimes cannot address another
runtime's queue directly. All messages pass through `RuntimeRouter`, which
validates identity, session scope, permissions, and liveness.

### Envelope

```python
@dataclass(slots=True, frozen=True)
class RuntimeMessage:
    message_type: RuntimeMessageType
    source_runtime_id: str | None
    target_runtime_id: str
    session_id: str
    signature: str
    payload: RuntimePayload
    created_at: str = ...
```

For a request, `source_runtime_id` is the runtime that generated `signature`. For
a response, the target is that requesting runtime and the same signature is
echoed. The router retains enough request-route information to validate the reply;
individual runtimes do not receive references to each other's mailboxes.

`source_runtime_id` may be null only at an external boundary. For example, the
orchestrator converts a frontend message into a message addressed to the main
agent and allocates a signature in that boundary namespace. Once inside the
runtime system, every request has a runtime source.

Initial command types:

- `runtime.status.get`
- `runtime.wait`
- `runtime.cancel`
- `runtime.instruction.send`
- `agent.message.submit`
- `tool.execute`
- `runtime.child.spawn`

Initial reply/event types:

- `runtime.registered`
- `runtime.status.changed`
- `runtime.progress`
- `runtime.result`
- `runtime.error`
- `runtime.not_found`

A status request should resolve in this order:

1. Call `check_status` on the active `RuntimeObject` if one exists.
2. Otherwise load the terminal or recovered `RuntimeRecord`.
3. Return `runtime.not_found` only if neither exists.

This avoids reporting "no longer exists" when the correct answer is "finished
successfully five minutes ago."

A status request does not replay the runtime's result. Status and result delivery
are deliberately different operations:

- `RuntimeRecord` answers whether the runtime is active or terminal.
- `runtime.result` or `runtime.error` carries the one-time response payload.
- the orchestrator sends that response to the parent runtime using the creation
  signature;
- the parent is responsible for appending any result it needs to retain to its
  own conversation or domain storage.

For a one-shot child runtime, terminal delivery order is:

1. The wrapped module returns a result or raises an error to its `RuntimeObject`.
2. The wrapper validates and stores terminal `status` and `updated_at`.
3. The wrapper emits the response to the orchestrator for dispatch to
   `parent_runtime_id` with `signature`.
4. The receiving parent's wrapper resolves its registered in-memory waiter.
5. The registry removes the terminal `RuntimeObject` after its worker cleanup is
   safe.

For an operation handled by a persistent runtime, the wrapper dispatches the
signed operation result, cleans up only that operation worker, updates its
aggregate `running`/`idle` status, and keeps the runtime registered.

The initial in-process system can guarantee one dispatch attempt during a healthy
process lifetime, but it cannot guarantee crash-safe exactly-once delivery. A
crash between steps 2 and 3 can leave a terminal status without a delivered
result. If crash-safe result delivery becomes a requirement, add a separate
durable event outbox/journal. Do not put the result back into `RuntimeRecord`.

### Waiting and replies

`RuntimeRequestController` now owns signed waits inside the requesting runtime.
The route is keyed by `(requesting_runtime_id, signature)` and supports:

- bounded waits;
- transient success/failure responses;
- cancellation and orchestrator-shutdown wakeup; and
- lifetime-unique signatures.

Progress subscriptions and multiple external observers remain future runtime
control-plane work.

The primary parent waiter must be registered before the child is started, so a
very fast child cannot finish before its response route exists. Observers added
after terminal delivery can retrieve status, but not replay the result.

The orchestrator dispatch loop must never wait on a runtime future. Only a
`RuntimeObject`'s worker or a frontend request coordinator may await results.

## User Input Routing

The new `RUN_MESSAGE` path is:

1. Resolve the session.
2. Resolve `session.main_runtime_id`, unless the request explicitly names another
   permitted agent runtime in a future contract.
3. Ask the registry for the active or rehydrated agent host.
4. If the host is idle, send `agent.message.submit`. If it is active, send
   `agent.instruction` instead of returning `signal.busy`.
5. Correlate the message or instruction with the frontend request signature and
   acknowledge its acceptance immediately.
6. The host applies an instruction at the next safe checkpoint and continues the
   same session-lifetime runtime state machine.
7. Final results are projected to `SESSION_UPDATED` and `RUN_RESPONSE` with the
   original frontend `request_id`.

Current `request_id` remains only at the frontend boundary. The gateway/orchestrator
keeps the temporary mapping between it and the main-agent request signature. All
internal correlation uses runtime IDs plus signatures.

An instruction does not start a second run and does not receive a second assistant
answer of its own. Its frontend lifecycle should be:

1. `signal.accepted` when the agent runtime mailbox accepts it;
2. a new correlated `signal.agent.instruction` state such as `queued`, `applied`,
   or `rejected`;
3. lifecycle completion at `applied` or `rejected` so `GatewayClient` does not wait
   for a separate `RUN_RESPONSE` under the instruction's `request_id`.

The active turn's eventual `RUN_RESPONSE` stays correlated with the original turn
request. The TUI may visually associate the instruction with that active turn,
but must not collapse the two frontend request IDs. This requires an event-contract
and `GatewayClient` lifecycle update when the behavior is implemented.

## Parallel Tool Execution

The current agent loop executes `normalized_tool_calls` in a `for` loop. The
target flow is:

1. Persist the assistant message containing all tool calls before starting any
   side effect.
2. Generate one signature and add one local request plan per tool call.
3. The agent runtime dispatches every ready plan to `session.tool_runtime_id`;
   dependent plans remain inside the agent runtime until ready.
4. The Standby Tool Runtime starts one supervised operation worker per admitted
   signature and runs independent operations in parallel. No per-call
   `RuntimeObject` or `RuntimeRecord` is created.
5. Await all required results while streaming progress independently.
6. Use each returned signature to place the result into the correct conversation
   position, preserving original model order rather than completion order.
7. Persist each tool result as it becomes terminal, then atomically mark the tool
   group complete.
8. Resume the model loop only after all required foreground results are available.

Parallel execution must be policy-controlled. Add fields to `ToolDefinition` or a
separate `ToolExecutionPolicy`:

```python
concurrency_class: "read_only" | "workspace_write" | "session_exclusive" | "custom"
resource_keys: tuple[str, ...]
max_parallel: int | None
supports_detach: bool
supports_cancel: bool
recoverable: bool
```

Safe defaults should be conservative:

- unknown tools: session-exclusive;
- `apply_patch`: exclusive workspace writer;
- shell: session-exclusive unless explicitly classified, because an arbitrary
  command can write files;
- known read-only tools: parallel up to configured session/global limits;
- delegate: parallel only within configured subagent and provider limits.

The requesting agent's `RuntimeRequestController`, not the Standby Tool Runtime,
owns group failure behavior:

- If the group has no dependency edges, all signed operations are independent.
  Wait for every operation to return, even if one fails.
- If the group contains dependencies and any dispatched operation fails, the
  request controller immediately cancels active sibling operations, cancels
  undispatched dependent plans locally, and returns control to the agent module
  with the failure.
- Cancellation produces a signed cancelled response for each already dispatched
  sibling so the agent can close every model-requested tool-call position.
- The group is logically failed as soon as the first failure arrives, but the
  agent does not send the next provider request until cancellation responses have
  closed all already dispatched tool-call positions.
- The agent may then ask the model to revise the plan. The Standby Tool Runtime
  does not infer whether calls are siblings or dependents.

Thus `wait-all` is the policy for independent parallel work, while a dependency
group is fail-fast under control of its requesting runtime.

Resource locks should be operation leases owned by the Standby Tool Runtime and
keyed by values such as
`workspace:<path>`, `session:<id>`, or `tool:<name>`. Acquire them in stable sorted
order to prevent deadlock.

## Runtime Dependencies

Dependency decisions belong to the requesting `RuntimeObject`, not the
orchestrator. The runtime has the conversation state, tool semantics, and result
content needed to decide whether another request is ready. The orchestrator sees
runtime payloads as opaque and must not infer an execution graph from them.

Suppose an agent wants B and A, where A depends on B:

```text
AgentRuntime request controller
  planned: B(signature=sig_b), ready
  planned: A(signature=sig_a), depends_on=sig_b

AgentRuntime -- dispatch B(sig_b) --> Orchestrator
AgentRuntime        keeps A local; no A request is dispatched yet

AgentRuntime <-- B response(sig_b) -- Orchestrator
AgentRuntime     evaluates B and builds/unlocks A
AgentRuntime -- dispatch A(sig_a) --> Orchestrator
```

The orchestrator performs only these actions:

1. Accept a ready request from the source runtime.
2. Route it to an existing target such as the Standby Tool Runtime, or create a
   new child `RuntimeObject` only when the request explicitly asks for one.
3. Apply global runtime-admission rules when a new runtime is created.
4. Route progress or the terminal response back to the requester under its
   signature.

It does not receive `depends_on`, decide whether B succeeded sufficiently, inject
B's result into A, or keep A blocked. Until the source dispatches A, A is a local
request plan rather than runtime work. If A targets the Standby Tool Runtime, it
never becomes a separate registered runtime at all.

### Runtime-side request scheduling

The request controller can implement simple dependency rules, a domain-specific
state machine, or both:

```python
self.requests.plan(
    RuntimeRequest(
        signature="sig_b",
        target_runtime_id=self.tool_runtime_id,
        payload=b_payload,
    )
)
self.requests.plan(
    RuntimeRequest(
        signature="sig_a",
        target_runtime_id=self.tool_runtime_id,
        payload=a_initial_payload,
        depends_on=("sig_b",),
    )
)

for request in self.requests.ready():
    self.runtime_client.spawn(request)
```

When the orchestrator later dispatches B's response, the runtime handles it:

```python
def handle_runtime_response(self, signature, response):
    self.requests.complete(signature, response)
    self.evaluate_dependencies()
    self.dispatch_ready_requests()
```

If A needs B's result, `evaluate_dependencies` builds or updates A's payload from
the locally retained response before dispatching A. If A only needs B to finish,
the same method may unlock A regardless of success. If B fails, the runtime may
cancel the local A plan, replace it with a recovery request, ask the model for a
new decision, or run A anyway. Those choices are runtime behavior, not
orchestrator policy.

Independent requests have no dependency and are dispatched together, allowing
the orchestrator's resource scheduler to run them in parallel.

Runtime-side dependency rules:

- Signatures identify dependencies within the requesting runtime's namespace.
- The request controller rejects duplicate signatures, missing references,
  self-dependencies, and static cycles in its own plan.
- A planned request consumes no operation worker, resource lease, or
  `RuntimeRecord` because it has not been dispatched.
- The parent owns received dependency results for as long as its logic needs them.
  Results are never retrieved from a child `RuntimeRecord`.
- If the source is cancelled, it cancels its undispatched request plans locally
  and sends cancellation messages for already dispatched operations or children.
- If a dependency is discovered after A has already been dispatched, the parent
  must cancel A if possible and submit a new request later. The orchestrator does
  not retroactively hold a running child.
- A runtime that discovers a dependency while executing changes itself to
  `waiting`, sends the required request, and resumes from its own state machine
  when the signed response arrives.

This design also limits deadlock risk: dependencies are normally local plans over
requests owned by one runtime. Cross-runtime status or instruction requests stay
asynchronous. A runtime should not synchronously wait on an ancestor runtime.

The initial in-process implementation does not recover an executing runtime's
local request plan after an AIIX crash. Durable continuation, if later required,
belongs in kind-specific runtime checkpoints or an event journal rather than the
minimal `RuntimeRecord`.

## Parent, Child, and Cancellation Semantics

Runtime relationships form a directed tree for origin and cancellation
propagation. Each requesting runtime owns its local request/dependency graph.

All `RuntimeObject` instances are operationally owned by the orchestrator. The
tree below describes origin and cancellation relationships only; a parent runtime
does not allocate, destroy, or directly own another runtime object. It asks the
orchestrator to create or cancel one.

Recommended ownership examples:

```text
session
  +-- main agent runtime
  +-- standby tool runtime
       +-- shell operation (transient; keyed by agent runtime + signature)
       +-- delegate operation (transient)
       |    +-- subagent runtime
       +-- detached-shell operation (transient)
            +-- shell-job runtime
```

A normal tool operation is not a node in the persisted runtime tree. It is
transient work supervised by the Standby Tool Runtime. Only a delegated agent or
independently continuing job becomes a child `RuntimeObject` with its own ID.

Cancellation defaults:

- cancelling an agent runtime cancels its local request plans and asks the
  Standby Tool Runtime to cancel active operations sourced by that agent;
- cancelling one tool operation does not cancel sibling operations unless the
  requesting agent adopts a fail-fast policy;
- stopping the Standby Tool Runtime is explicit and cancels all of its active
  operations before closing it;
- a detached job does not inherit parent-operation completion, but remains
  orchestrator-owned; explicit runtime cancel, session stop, or a clean
  orchestrator shutdown terminates it in the first version;
- orchestrator shutdown requests cancellation, persists unresolved in-process
  work as interrupted/lost, and invokes each owned runtime's shutdown hook. After
  an unclean crash, recovery may reattach a surviving supervisor-backed job and
  restore orchestrator ownership.

Do not allow synchronous cyclic waits. The runtime request controller rejects
cycles in its local plan, and runtime messages remain asynchronous. The structured
ownership rule should prohibit a child from synchronously waiting on an ancestor;
cross-runtime status and instruction exchanges do not block the target runtime.

## Persistence and Session Model

### Session references

Add stable runtime references without embedding high-frequency runtime logs into
the session JSON:

```python
class SessionRecord:
    main_runtime_id: str
    tool_runtime_id: str
    runtime_ids: list[str]
```

`runtime_ids` may be replaced by a repository query index if session files become
too large. `main_runtime_id` and `tool_runtime_id` are the important direct
routing pointers. Both refer to persistent standby runtimes for the session.

The agent-identity cutover is complete. `AgentRecord.runtime_id`, its session map
key, and the corresponding `RuntimeRecord.runtime_id` are the same value. No
parallel agent identifier or metadata alias is retained.

Likewise, a separate persisted run identifier is not needed for control-plane routing.
The cutover is complete: the RuntimeOperationKey signature identifies the live
turn, while transcript and compact conversation metadata preserve durable facts.

### Separate runtime repository

Add a `RuntimeRepository` to `StorageProvider`, preferably one JSON record per
runtime under the workspace rather than rewriting the full session file on every
heartbeat or output update. It should support:

- `create(record)` with duplicate-ID protection;
- `load(runtime_id)`;
- `update(record)`;
- `list_by_session(session_id)`;
- `list_active()` for recovery;
- retention/pruning of terminal records.

High-volume stdout/stderr may still be written by the responsible runtime to
artifact files. Paths or excerpts are returned in its response event; they do not
become fields on the shared `RuntimeRecord`.

Standby Tool Runtime artifacts are isolated per operation. The retention manager
applies configured age and byte quotas after an operation is no longer active;
the policy does not add fields to `RuntimeRecord`.

### One status authority

`RuntimeRecord` is the only operational execution authority. `RunRecord.status`
has been deleted. `CommandToolCallRecord.status` remains a durable direct-command
history field and must become an immutable outcome summary when generic command
runtime control lands.

## Crash and Recovery Behavior

At workspace initialization, the implemented in-process recovery path:

1. Loads every nonterminal runtime record before any live runtime is registered.
2. Marks every orphaned in-process record `lost` and persists that transition.
3. Records bounded recovery facts in the owning session and agent metadata.
4. Recreates stable main-agent and Standby Tool hosts for non-stopped sessions as
   fresh `idle` wrappers.
5. Leaves one-shot subagents and unrecoverable jobs `lost`; it does not replay
   ambiguous work or synthesize a result from lifecycle-only records. Healthy
   supervisor-backed shell jobs are exempted and reattached.
6. Reports workspace readiness only after reconciliation and host recreation.

Supervisor-backed shell-job validation, reattachment, heartbeat recovery, and
terminal manifest reconciliation are implemented by `ShellExecutionUnit`.

Recommended kind-specific recovery:

- agent host: recreate in `idle` state;
- incomplete agent run/model call: mark interrupted, do not blindly replay the
  user turn because provider-side effects may be ambiguous;
- Standby Tool Runtime: recreate in `idle`; its pre-crash in-memory operation map
  is gone;
- incomplete foreground tool operation: its Job Runtime and spool remain
  inspectable, while the ambiguous parent model turn is interrupted rather than
  replayed;
- completed tool response not delivered before the crash: do not synthesize or
  replay it from the Standby Tool Runtime record;
- durable shell job: reattach through its supervisor as described in
  `thoughts.md`;
- subagent turn: same policy as an agent turn unless it has its own durable
  continuation checkpoint.

## Error Model

`RuntimeRecord` stores only a failure status such as `failed`, `cancelled`, or
`lost`. The error message belongs to the one-time `runtime.error` response sent
through the orchestrator under the request signature.

If durable diagnostics are needed later, use bounded operational logs or an event
journal. Do not turn the lifecycle record into a result/error payload store.

Tracebacks may be logged locally but should not automatically be sent to the
model or frontend. Provider secrets and command environment values must never be
stored in runtime metadata.

## Backpressure and Limits

Implementation status: global/session/parent runtime leases, global/session/tool/
provider operation leases, bounded admission waiting, and bounded instruction and
signed-request mailboxes are implemented by `runtime_scheduler.py`. Shell output
uses the disk-backed job spool and bounded result tails instead of an in-memory
command-output buffer. Terminal-record and reserved-temp retention are implemented
by `runtime_retention.py`.

Parallel runtime creation and Standby Tool operations need explicit limits from
the first implementation:

- global active-runtime limit;
- per-session active-runtime limit;
- per-agent child-runtime limit;
- per-tool operation and per-provider limits;
- per-session Standby Tool operation-worker limit;
- bounded mailbox sizes;
- bounded in-memory stream buffers;
- scheduler queue timeout distinct from execution timeout;
- terminal-record retention policy.

Standby Tool artifacts remain under `.aiix/temp`; configured age and byte quotas
apply only after their operation is inactive.

On overload, return a typed admission result. Do not silently create unbounded
threads or queues.

Python threads are acceptable for the first migration because model I/O, process
waiting, and most tool work are I/O-bound. The abstraction must not promise forced
thread termination; cancellation remains cooperative except where a subprocess
supervisor can terminate a process tree.

## Required Code Changes

### New modules

Recommended initial layout:

```text
src/aiix/runtime/control/
  contract.py          RuntimeMessage, payloads, enums, snapshots, errors
  object.py            RuntimeObject wrapper, worker supervision, RuntimeContext
  module.py            small RuntimeModule domain-execution protocol
  registry.py          active-object index and durable lifecycle lookup
  router.py            validated message delivery and replies
  scheduler.py         limits, queues, resource leases
  request_controller.py runtime-owned request plans and dependency evaluation
  factory.py           module construction and standard wrapper creation
  awaiter.py           wrapper-owned signed result/status wait primitives
  agent_module.py      agent domain behavior wrapped by RuntimeObject
  standby_tool_module.py persistent agent-facing tool dispatcher
```

The exact package split can be reduced in the first patch, but the contracts,
registry, and concrete implementations should not all be placed in
`orchestrator.py`.

### `src/aiix/domain/models.py`

- Add the minimal `RuntimeRecord` and validated runtime status/kind values.
- Add `main_runtime_id` and runtime references to sessions.
- Migrate existing agent identifiers toward using their runtime IDs directly;
  avoid adding an `runtime_id` field to `RuntimeRecord`.
- Require the current `SESSION_SCHEMA_VERSION`; reject older records rather than
  migrating or interpreting them.

### `src/aiix/storage/base.py` and `src/aiix/storage/filesystem.py`

- Add `RuntimeRepository` to `StorageProvider`.
- Implement atomic create/update/load/list methods.
- Add indexes or bounded scans for session and active-runtime lookup.
- Store large outputs as runtime-owned artifacts when needed; return their
  references through response events, not `RuntimeRecord`.
- Ensure recovery can distinguish missing, terminal, stale, and corrupt records.

### `src/aiix/bootstrap.py`

- Replace statically shared mutable execution paths with `RuntimeFactory`,
  `RuntimeRegistry`, `RuntimeRouter`, and `RuntimeScheduler` wiring.
- Keep model gateways, tool definitions, prompt/config services, and storage as
  injected shared dependencies.
- Stop building a dedicated shared subagent `AgentRuntime`; use the same agent
  module through standard per-agent `RuntimeObject` wrappers.
- Create one persistent Standby Tool Runtime per active session around the shared
  tool registry/policy services.
- Start recovery before accepting frontend requests.
- Stop runtime-owned engines through registry ownership.

### `src/aiix/orchestration/orchestrator.py`

- Use registry queries and runtime-owned signed response waits exclusively.
- Change `_handle_run_message` to resolve and message the session's main agent
  runtime.
- Change `_handle_run_stop` to cancel the run/runtime subtree by ID.
- Replace `_handle_tool_exec` and `_execute_tool` thread creation with routing to
  the session's existing Standby Tool Runtime.
- Remove thread creation, joins, cancellation-token ownership, and worker
  supervision from the orchestrator; call the corresponding `RuntimeObject`
  methods through the registry.
- Route runtime status/query/cancel/instruction messages.
- Project internal lifecycle events to existing frontend signals.
- Keep the dispatch loop nonblocking.
- On shutdown, stop admission, cancel or detach by policy, persist reconciliation,
  and then close services.

### `src/aiix/runtime/agent.py`

- Convert the reusable model/tool loop from an `AiixUnit` runtime into an
  `AgentModule` wrapped by `RuntimeObject`.
- Remove thread, unit lifecycle, generic status, and supervision concerns from the
  agent module.
- Accept `RuntimeContext` containing cancellation checkpoints, progress emission,
  request planning, and signed response waiting supplied by the wrapper.
- Replace blocking `ToolGateway.execute` calls with signed messages to
  `session.tool_runtime_id` plus wrapper-owned response waits.
- Persist the assistant tool-call message before child execution.
- Dispatch eligible signed tool operations as a group and gather results in stable
  model order.
- Persist each terminal tool result promptly.
- Preserve cancellation checkpoints before/after model calls and waits.
- Continue to use canonical inference structures; runtime control metadata must
  not leak into provider adapters.

### `src/aiix/runtime/tool_gateway.py`

- Replace `ToolGateway.execute` as the orchestrated abstraction with a
  `RuntimeClient.send_tool` / `await_response` interface targeting the persistent
  Standby Tool Runtime.
- The direct `LocalToolGateway` fallback is deleted. `AgentRuntime` requires an
  explicit gateway, and tests that execute tools must use the production runtime
  route.
- Add `parent_runtime_id` and caller-generated signatures; do not rely on frontend
  `request_id` internally.

### `src/aiix/runtime/tool_registry.py`

- Add concurrency, cancellation, detach, recovery, and resource metadata.
- Separate argument validation/definition lookup from execution.
- Let `StandbyToolModule` select handlers while `RuntimeObject` starts and
  supervises each accepted operation worker.
- Ensure handlers receive a runtime-aware context without gaining direct access
  to the worker thread or global registry internals.

### `src/aiix/runtime/control/request_controller.py`

- Store each runtime's local planned, dispatched, and completed requests by
  signature.
- Validate duplicate/missing signatures, self-dependencies, and static cycles.
- Expose only ready requests to the runtime's `RuntimeClient`.
- Deliver signed responses back into the owning runtime's state machine.
- Allow concrete runtimes to decide success conditions, build dependent payloads,
  cancel plans, or select recovery requests.
- Keep plans and received results out of `RuntimeRecord` and out of the
  orchestrator.

### `src/aiix/runtime/control/scheduler.py`

- Limit admitted runtimes globally and per session/tool/provider.
- Acquire and release resource leases for already dispatched runtimes.
- Queue work when execution capacity is unavailable.
- Do not inspect request dependencies or runtime payload semantics.

### `src/aiix/runtime/subagent.py` and `delegate_tool.py`

- Keep profile resolution, nested `AgentRecord` creation, task composition, and
  result parsing.
- Keep subagent engine creation and awaiting inside the one-shot runtime module.
- Return `subagent_runtime_id` in operational results and lifecycle events.
- Decide explicitly whether delegation is foreground, detached, or configurable.
- Preserve the no-recursive-delegation tool set for coding subagents.

### `src/aiix/runtime/shell_tool.py`

- Implement the process/job layer in `thoughts.md` as a `ShellJobModule` wrapped
  by `RuntimeObject`.
- Let the module supervise its subprocess while `RuntimeObject` supervises the
  Python worker executing the module.
- Stream output through `RuntimeContext`.
- Persist job artifact references and health state.
- Map runtime cancellation to process-tree termination.

### `src/aiix/orchestration/event_contract.py` and `event_sink.py`

- Do not expose every internal runtime message initially.
- Add runtime IDs to relevant existing lifecycle payloads where useful.
- Add a correlated agent-instruction lifecycle (`queued`, `applied`, `rejected`)
  so a concurrent `RUN_MESSAGE` can finish its frontend request lifecycle without
  receiving a separate `RUN_RESPONSE`.
- Add generic frontend runtime-status/query events only when CLI/TUI functionality
  needs them.
- Preserve the current first-reply handshake and request correlation rules.
- Project tool/subagent lifecycle from runtime status changes to avoid duplicate
  competing emitters.

### `src/aiix/orchestration/session_service.py`

- Create/attach both `main_runtime_id` and `tool_runtime_id` with a new session.
- Rehydrate or repair both persistent runtimes on resume.
- Keep transcript/outcome summaries separate from operational runtime status.
- Make lifecycle projections idempotent.
- Replace broad scans where runtime indexes can provide direct lookup.

### CLI and TUI

The first backend refactor should preserve the current visible events, so the CLI
and TUI need little immediate change. Later additions can expose:

- runtime tree/list;
- status by runtime ID;
- progress/output tail;
- cancel or send instruction;
- attach to a detached job.

The frontend must remain a consumer of projected typed events. It must not hold or
mutate backend `RuntimeObject` instances.

## Hard-Cutover Plan

There is no compatibility phase. A phase is complete only after its replacement
is wired everywhere and the superseded implementation, aliases, fixtures, and
documentation are removed.

### Phase 0: lock current behavior with tests

- Add regression coverage for one active main-agent turn, interrupt behavior,
  tool inversion, subagent isolation, direct command tools, and shutdown.
- Add a test with two model-returned tool calls proving current ordering and
  persistence expectations before changing concurrency.

### Phase 1: introduce runtime records and registry around existing workers

- Add runtime contract, wrapper, repository, registry, and state-machine tests.
- Move existing `_execute_run` work into an agent module wrapped by
  `RuntimeObject`.
- Move existing `_execute_tool` work into a persistent Standby Tool Module wrapped
  by `RuntimeObject`.
- Verify wrapper-owned thread creation, status checks, cancellation, unexpected
  worker-exit detection, and cleanup.
- Route tool responses through the requesting runtime's transient request
  controller and delete the global waiter registry.
- Project existing frontend events unchanged.

This phase removes the global waiter registry without yet changing the model loop.

### Phase 2: add stable agent and tool runtimes with session routing

- Create/rehydrate one main agent runtime and one Standby Tool Runtime per session.
- Store `main_runtime_id` and `tool_runtime_id` and route messages to their
  mailboxes.
- Convert a concurrent user message into an acknowledged, ordered instruction for
  the active agent runtime.
- Correlate each accepted turn with a signature owned by the main agent runtime,
  persist only compact immutable outcome metadata, and keep `RunRecord` deleted.

### Phase 3: convert tool operations and subagent child runtimes

- Add the runtime-owned request controller and signed-response handling.
- Change tool calls to signed requests sent to the existing Standby Tool Runtime;
  do not create a runtime per call.
- Convert delegation to a subagent runtime.
- Add generic status, wait, cancel, and signed response dispatch. Result lookup
  from a runtime record is intentionally unsupported.
- Keep tool execution sequential initially to isolate lifecycle correctness from
  concurrency correctness.

### Phase 4: enable policy-controlled parallel tools

- Add the Standby Tool Runtime's bounded operation pool and local resource leases.
- Persist assistant tool-call intent before dispatch.
- Dispatch a group to the Standby Tool Runtime, gather signed results in model
  order, and let the parent agent persist each received result independently.
- Implement wait-all for groups with no dependency edges and request-controller
  fail-fast/cancel-siblings behavior for dependency-bearing groups.

### Phase 5: durable shell jobs and recovery (implemented)

- Implement the supervisor/artifact design from `thoughts.md`.
- Reattach recoverable process jobs after restart.
- Expose agent/core status, wait, read, and cancel tools after backend recovery
  semantics are stable.

### Phase 5.1: frontend runtime controls and observers (implemented)

- Add typed `request.runtime.*`, `signal.runtime.*`, and `info.runtime.*` events.
- Reuse `RuntimeRouter` for session ownership, status, cancellation, and Agent
  Runtime instruction delivery.
- Add shared `/runtime.*` CLI/TUI commands with non-blocking correlation.
- Add opt-in per-runtime or per-session lifecycle projection without making the
  normal chat stream noisy.

### Phase 6: finish the hard cutover (implemented)

- Removed duplicate tool/subagent lifecycle emitters and legacy run services.
- Updated `docs/spec.md`, `docs/event-communication-contract.md`,
  `docs/subagent.md`, `docs/interface-protocol.md`, and `AGENTS.md` routing.

## Verification Plan

Add focused tests for:

- valid and invalid lifecycle transitions;
- wrapper-owned worker start, idle reuse, join, and terminal cleanup;
- unexpected worker exit detection through `check_status`;
- nonblocking status snapshots while a model call or tool operation is in flight;
- immediate instruction acknowledgement, ordered queuing, and application at each
  defined agent safe checkpoint;
- cooperative cancellation and subprocess-specific cancellation hooks;
- thread-safe mailbox delivery while the wrapped module is running;
- conversion of an uncaught module exception into terminal status plus a signed
  error response;
- exactly-once terminal completion under racing success/cancel updates;
- query of active, terminal, lost, and unknown runtime IDs;
- uniqueness of signatures within one requesting runtime and safe reuse of the
  same signature value by different runtimes;
- request/result routing by `(requesting_runtime_id, signature)`, including tools
  that finish in reverse order;
- main-agent and Standby Tool Runtime creation, persistence, resume, and repair;
- Standby Tool Runtime idle/running transitions based on its active-operation
  count and termination only after an explicit stop or supervisor failure;
- isolation of a handler exception to one signed operation while the Standby Tool
  Runtime remains available;
- operation-key isolation when two agent runtimes use the same signature value;
- runtime message authorization across sessions;
- parent/child cancellation and detached-child behavior;
- prevention of cyclic waits;
- runtime-controller dependency ordering, missing signature rejection, and local
  cycle rejection without orchestrator involvement;
- runtime-specific behavior after dependency success, failure, and cancellation;
- dependent payload construction from a received response before child dispatch;
- confirmation that an undispatched request plan creates no `RuntimeRecord` and
  consumes no worker slot or resource lease;
- multiple observers awaiting one runtime;
- bounded mailbox and scheduler overload responses;
- parallel read-only tools and serialization of conflicting tools;
- stable tool-result ordering despite reverse completion order;
- wait-all behavior for an independent operation group;
- request-side sibling cancellation and cancelled-result completion for a failed
  dependency-bearing group;
- parent-agent persistence of each dispatched result before group completion;
- subagent status/query/cancel independent of the parent wait;
- AIIX shutdown during model, tool, subagent, and shell execution;
- restart reconciliation for in-process lost work and supervisor-backed jobs;
- no secret values in runtime records, progress, errors, or artifacts;
- isolated `.aiix/temp` operation directories with active-path protection and
  configured age/byte cleanup;
- CLI/TUI lifecycle rendering against only the current event contract.

Run the existing full regression pass after every cross-layer phase.

## Resolved Design Decisions

- The main agent runtime lives for the entire session.
- A second user message is accepted as an instruction to the active agent runtime,
  not rejected as busy. Status and control acceptance are immediate; domain
  application follows the safe-checkpoint rules above.
- Tool concurrency is exclusive by default. A tool must explicitly opt into a
  less restrictive concurrency class.
- Independent signed tool operations use wait-all. A dependency-bearing request
  group uses request-side fail-fast: the agent runtime cancels siblings and local
  dependents after the first failure.
- Every runtime is owned by the orchestrator. Logical parent relationships do not
  transfer ownership.
- Subagent runtimes are one-shot. Session state retains enough information to
  create another one when needed.
- Standby Tool Runtime working files and artifacts default to `.aiix/temp`, with
  isolated operation directories and active-safe retention limits.
- `RuntimeObject.check_status()` is responsive at any time. Ordinary instructions
  are accepted immediately and applied by the wrapped module at a safe checkpoint;
  cancellation and other wrapper-level controls may act immediately.

## Implemented First Deliverable

The first hard-cutover deliverable now includes:

1. `RuntimeRecord` plus filesystem repository;
2. the standard `RuntimeObject` wrapper with validated state transitions,
   supervision, cancellation, mailbox, request controller, and awaiter;
3. the agent module and persistent Standby Tool Module extracted from the current
   worker functions;
4. runtime IDs on tool and run lifecycle events;
5. query/cancel by runtime ID;
6. recovery that marks abandoned in-process work as lost/interrupted.

This slice created the control plane and observability required by the later
parallel system. Subagents, policy-controlled independent tool groups, and
supervisor-backed detached jobs have also moved onto that runtime foundation;
frontend runtime controls and observers now use the same foundation, while
broader resource admission remains.

## Summary

The proposed `RuntimeObject` direction aligns with AIIX's backend-first,
event-driven architecture and generalizes the existing tool inversion cleanly.
The key design adjustment is to make `RuntimeObject` the standard execution shell
instead of reimplementing control behavior in every agent and tool. AIIX needs
three distinct concepts:

- `RuntimeRecord` for minimal durable identity and lifecycle status;
- `RuntimeObject` for status checks, worker supervision, cancellation, mailbox,
  signed waits, dependency control, and response emission;
- `RuntimeModule` for the wrapped agent, subagent, standby-tool, or job domain
  behavior.

`RuntimeRegistry` is only the active-object index and lifecycle repository bridge;
it does not need a separate `RuntimeHandle` abstraction. The orchestrator routes
messages between wrappers and applies global admission limits, but it neither
manages their threads nor decides their dependencies.

With that separation, the orchestrator can route user input to a stable main-agent
runtime, route tool calls to a stable Standby Tool Runtime, create only subagents
and detached jobs as child runtimes, allow safe parallel tool operations, and
answer runtime status requests after live executors are gone. Runtime IDs name
persistent participants or independently continuing work; caller-generated
signatures identify individual requests and tool operations. No separate agent,
run, or tool-call ID is needed in the target control plane. Direct shared mutation
should remain forbidden; typed, orchestrator-routed messages provide the
cross-interaction capability without sacrificing lifecycle integrity.
