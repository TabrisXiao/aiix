# aiix refactor keeper

A running record of divergences between the intended runtime architecture and the
current implementation. Items here are **recorded, not scheduled** — nothing in this
file is being fixed as it is written.

Each item carries a confidence marker:

- **confirmed** — traced in code, evidence cited
- **decision** — not a defect; an architectural choice that needs to be made
- **unverified** — suspected, needs tracing before acting

---

## Target architecture

Every component (agent, subagent, shell executor, future modules) runs
independently, thread-like. Each is wrapped in a `RuntimeObject` that provides the
thread-like behavior and is the only channel to the outside.

`RuntimeObject`s **never talk to each other directly**. All messages and requests go
to the Orchestrator over the event bus; the Orchestrator dispatches to the correct
target.

There are two kinds of participant, and they are not the same thing:

- **Runtimes** — owned by the Orchestrator, which starts and terminates them and
  tracks their lifecycle status.
- **Ports** — addressable endpoints that are merely routed to. They have an ID so
  messages can reach them, but no lifecycle status and no `RuntimeObject`. The
  interface is a port (see D2).

A `RuntimeObject` must provide:

1. start / terminate
2. status: `idle`, `busy`, `error`
3. send and receive information to/from the Orchestrator, using the event contract
   so the Orchestrator can parse and route it
4. scheduling tools so a runtime can order its own requests

Point 4 exists because dependencies are private to the requester. Two requests may
be filed at once but need serial execution; the Orchestrator cannot know that, so
the requesting runtime holds the graph and files a dependent request only once its
dependencies close.

### Request lifecycle

Every request gets exactly one **handshake** — `accepted` or `rejected` — which is
not a response. A rejected request is closed immediately and carries no responses.

An accepted request then receives **one or more responses**. Each response carries a
flag marking whether the request is finished. Zero or more non-final responses may
arrive; exactly one final response closes the request.

```
agent files shell job request
  -> orchestrator finds no runtime that can receive it
  -> orchestrator creates a shell job runtime
  -> HANDSHAKE: accepted            (request is open, not finished)

  -> response #1, final=false       carries runtime_id
     agent appends "started the job: <job_id>" to context

     ... job runs, optional further non-final responses ...

  -> response #N, final=true        carries the result or the error
     REQUEST CLOSED
```

Acceptance never closes a request. A request is open from acceptance until its final
response, so the requester holds a pending entry for exactly that window. This
applies to **all** requests, not just shell jobs.

When a runtime is **busy**, it still accepts. The request waits in the runtime's
inbox until the runtime finds a safe point to handle it. Accepting is safe precisely
because acceptance carries no promise of completion.

> This supersedes an earlier two-level formulation in which acceptance *closed* the
> request and the work was tracked separately as pending. Making the `runtime_id`
> acknowledgement a non-final response collapses both levels into one open request,
> and removes the awkward state where a request was "finished" while its work was
> not.

---

## Aligned — recorded so it is not re-litigated

**A1. Requester-side dependency scheduling exists.** `RuntimeRequestController`
([runtime_request.py:23](src/aiix/runtime/runtime_request.py:23)) implements point 4
with `plan` / `plan_independent_group` / `ready` / `complete` / `cancel`, and
explicitly documents that it lives with the requester because only the requester
knows the ordering. It is owned per-runtime, not per-operation
([runtime_object.py:180](src/aiix/runtime/runtime_object.py:180)), so it *can* hold
state across turns — see G1 for why it currently does not.

**A2. Transcript writes belong solely to the agent runtime.** Every
`save_message*` call now lives in `agent.py`. The cross-runtime write path
(`ShellExecution` writing into the agent's transcript) was removed, along with the
duplicate ingestor path in the agent loop.

**A3. Exactly one handshake per request.** `signal.accepted` / `signal.busy` /
`signal.error` are contractually the single first reply
([event_contract.py:62](src/aiix/orchestration/event_contract.py:62)).

**A5. The requester already holds the request, correlated by signature.** For a tool
call the *agent* runtime is the requester: the orchestrator resolves
`exec_request.source_runtime_id` and calls `source_runtime.requests.mark_dispatched(signature)`
([orchestrator.py:138-144](src/aiix/orchestration/orchestrator.py:138)), then routes
the result back to that same runtime. So there is no ambiguity about who holds a
pending entry for `start_subagent` — the agent runtime does, keyed by the tool-call
signature.

This substantially de-risks G0/G1. The change is smaller than it first appears: the
existing tool result becomes `respond(final=False)` carrying the `runtime_id`, and
the later completion becomes `respond(final=True)` against the *same* signature. The
correlation key already exists and is already plumbed.

**A4. The two-phase *context* shape is already correct.** A start acknowledgement is
appended carrying its `runtime_id` and ends the turn without another inference
(`ToolResult.yield_after_append`); the completion arrives later and triggers exactly
one inference. This is the context behavior the lifecycle describes — what is
missing is the pending *bookkeeping*, not the context shape.

---

## G0. The pending-resolution mechanism exists; background work bypasses it — **confirmed**

**Severity: high.** This is the root cause. G1, G2 and G3 are all consequences of it,
and collapse into a single piece of work once this is fixed.

The lifecycle described above is already implemented for *synchronous* work:

```
RuntimeMessageType.RESULT + RuntimeResult
  -> router: target.requests.complete(signature, value, success=...)
  -> resolves a pending entry in the REQUESTER's own controller
```

Evidence: [runtime_router.py:204-211](src/aiix/runtime/runtime_router.py:204),
dispatched from [orchestrator.py:1643](src/aiix/orchestration/orchestrator.py:1643)
for standby tool results. The full cycle — `plan` → `mark_dispatched` → pending →
`complete` → `await_response` — is exercised in
[test_runtime_router.py:169-182](scripts/test_runtime_router.py:169).

**Subagent and shell-job completions do not use this path.** They go through
`RuntimeInput`, which enters as a brand-new session message with no link to the
request that spawned the work.

The two paths split one responsibility:

| | correlates to a request | wakes an idle runtime |
| --- | --- | --- |
| `RuntimeResult` | yes — by signature | no; assumes a waiter |
| `RuntimeInput` | **no** | yes |

`requests.complete()` resolves a pending entry, but background work has already
caused the agent to yield, so no one is awaiting that signature. `RuntimeInput` was
introduced to wake the idle runtime, and lost the correlation in the process.

**The missing capability is narrow:** when a result arrives for an *idle* target
runtime, resolving its pending request must also trigger a turn. Neither path does
this today.

**Proposed fix.** Deliver background completions as `RuntimeResult` routed by the
originating request signature, and extend the router so that resolving a pending
request on an idle runtime also wakes it. `RuntimeInput` then disappears rather than
being renamed.

Open question for this work: a `RuntimeResult` carries `value` + `success`, but the
woken agent also needs model-visible *content* and a deterministic `info_id` for
idempotent persistence. Decide whether those ride inside `value` or whether the
result payload gains explicit fields.

---

## G1. Requests are closed at acceptance, never held pending — **confirmed**

**Severity: high.** This is the core mechanism of the intended lifecycle.
**Consequence of G0** — fix together.

At the end of every tool turn the agent completes and then forgets *all* tool
requests, including the one that just spawned background work:

```python
# agent.py:644-649
finally:
    for signature in signatures:
        request = request_graph.get(signature)
        if request.status not in {"succeeded", "failed", "cancelled"}:
            request_graph.cancel(signature)
    request_graph.forget(signatures)
```

So at the moment the agent yields to await a subagent or detached job, its
`pending_requests` count is **zero** while that work is still running.

The acceptance is being treated as the whole request. There is no record that the
agent is waiting on anything, which costs:

- no way to distinguish "idle" from "idle, awaiting 3 background jobs"
- no orphan detection — if a job runtime dies without submitting a completion,
  nothing notices the request never resolved
- no logical timeout or cancellation of the outstanding request (only the job
  runtime can be cancelled, not the agent's expectation of it)
- resume after restart cannot reconstruct what the agent was waiting for

**Proposed fix.** Keep the request in the controller when the tool result carries a
spawned `runtime_id`, transitioning it to a `pending` state instead of completing +
forgetting it. Resolve it when the matching completion arrives. This needs:

- a `pending` status in `RuntimeRequestController` (`_TERMINAL` currently
  `{succeeded, failed, cancelled}`)
- a correlation key from spawned `runtime_id` back to the originating request
  signature — the completion currently carries `job_id`/`runtime_id` in content,
  but nothing links it to the request that started it
- durability, if pending requests should survive a restart

---

## G2. Two different runtime → orchestrator channels — **RESOLVED**

Both are ports now.

- Background completions send a `RequestResponse` package (`stage=close`).
- `request.tool.exec` is gone from the bus: `RuntimeToolGateway.execute` and
  `execute_direct_tool_call` both send a `tool_exec` package to whichever standby tool
  runtime `get_any_port` supplies. The `EventType.TOOL_EXEC` dispatch registration is
  removed; the type remains in the contract only as the payload shape.

**The inbox now serves runtimes with different concurrency shapes**, which required
generalizing the wake:

- `queue_instruction` announces *every* accepted package, not only when the runtime is
  idle. What to do about it is the receiver's policy — a single-operation agent starts a
  turn only when idle, while the standby tool runtime starts another operation whenever
  it has capacity.
- Retiring an operation re-announces a non-empty inbox regardless of whether other
  operations remain. Without this, a runtime serving eight operations would strand
  queued packages until *all* of them finished.
- A package that cannot start is returned with `notify=False`. Re-announcing it would
  spin; freed capacity announces the inbox anyway.
- `_handle_tool_exec` distinguishes *retryable* refusal (full — hold the package) from
  genuine failure (report it), so a busy runtime never fails a tool call that could run.

---

## G2 (original finding). Two different runtime → orchestrator channels — **confirmed**

**Severity: medium.** Works today; violates the "one contract" intent of point 3.
**Consequence of G0** — routing completions as `RuntimeResult` removes the second
channel, since results already ride the router.

| Path | Mechanism |
| --- | --- |
| agent asks to run a tool | `request.tool.exec` — a real event on the bus |
| background runtime reports completion | `RuntimeInputSink`, a direct Python callable |

The completion path does reach the bus, but only because
`Orchestrator._submit_runtime_input`
([orchestrator.py:1234](src/aiix/orchestration/orchestrator.py:1234)) converts the
call into an event on the runtime's behalf. The runtime itself never emits an event.

Two mechanisms for one concept means the event contract is not the single description
of runtime↔orchestrator traffic, and a wire transport later would have to bridge two
shapes.

**Proposed fix.** Give background runtimes an event-emitting handle so completion is
filed as a contract event like any other request, and the sink callable disappears.

---

## G3. `RuntimeInput` is misnamed — **superseded by G0**

**Severity: low on its own; do not fix independently.**

The name is genuinely ambiguous: "Runtime" picks neither of the two runtimes
involved, and the destination is not a runtime at all — the only routing field it
carries is `session_id`.

But renaming it is the wrong fix. Per G0 the type is the wake-up half of a late
`RuntimeResult`; in the target model this value is not a new thing entering the
session, it is the resolution of work the agent is explicitly waiting on. A rename
would fix the ambiguity while preserving the wrong concept.

An earlier draft of this file proposed `SessionInput`. That is **withdrawn** — it
encodes "unsolicited message arriving at a session", which is exactly the framing G0
identifies as incorrect.

**Resolve by deleting the type as part of G0, not by renaming it.**

Note for whoever picks this up: an argument was made that result-flavored names
("RuntimeReport", "CompletionResult") would invite a private return channel. That
argument is withdrawn — the risk comes from bypassing the Orchestrator, not from the
word "result". The target model routes results through the Orchestrator, so it does
not apply.

---

## D1. Multi-response requests and busy admission — **design record**

Adopted model, and what the current code needs to support it.

### What it buys

**It dissolves the idle-handoff race (G7 / the TOCTOU fallback).** Today admission is
asymmetric: an idle runtime gets `start_operation`, a busy one gets
`queue_instruction` — and the instruction mailbox is scoped to an *operation*, so it
raises when the runtime is idle
([runtime_object.py:372-376](src/aiix/runtime/runtime_object.py:372)). That asymmetry
is what creates the window where a turn ends between the activity check and delivery.

Under "always accept into one runtime-level inbox, drain at a safe point", the two
paths merge and the race cannot occur. The fallback added in
`Orchestrator._handle_run_message` becomes dead code and should be removed as part of
this work.

### `RuntimeRequestController` changes required

Current model is single-response and one-shot
([runtime_request.py](src/aiix/runtime/runtime_request.py)):

- states: `planned` → `dispatched` → `succeeded` | `failed` | `cancelled`
- `response: Any` — a single slot
- `complete()` raises if the request is already terminal
- `forget()` refuses non-terminal requests

Needed:

- an `accepted` state between `dispatched` and terminal — `dispatched` means "handed
  to the orchestrator", `accepted` means "the target confirmed receipt". They differ,
  because `dispatched` → `rejected` is a legal outcome.
- `complete(...)` becomes `respond(signature, value, *, final: bool, success: bool)`.
  Non-final responses record and notify without leaving the open state.
- response retention — see open questions.

### Rejection must stay possible

"Always accept" cannot be unconditional or the inbox grows without bound. Legitimate
rejections are capacity and lifecycle, not busyness:

- inbox full — `RuntimeMailboxFullError`, bounded by `max_pending_requests` (64)
- runtime closed or terminating
- malformed or unroutable request

### Required for safety: synthesized final responses

**This is the one thing the model does not survive without.** If only a final response
closes a request, a runtime that dies without sending one leaves a permanently open
request. Today this is hidden because the agent `forget`s everything at end of turn
(G1); once requests genuinely stay open, the leak becomes real.

The Orchestrator already observes runtime lifecycle
(`runtime_registry.subscribe` → `_on_runtime_updated`, terminal statuses
`succeeded` / `failed` / `cancelled` / `lost`). It must map "runtime reached a
terminal state" to "synthesize a final failure response for every request still open
against it". Without this there is no orphan detection and pending entries leak.

### Settled

**Multiple responses per request are always supported by the contract. Whether a
response wakes the runtime is decided by the receiving runtime itself.**

These are two separate layers and must not be collapsed:

| Layer | Owner | Content |
| --- | --- | --- |
| transport | the contract | a request may carry 0..n non-final responses plus one final |
| wake policy | the receiving runtime | what each response is worth to *this* runtime |

The sender only states a fact about the work — `final: true/false`. It never states
what the receiver should do about it. This is the same boundary that ruled out a
`trigger_inference` field: a sender must not dictate receiver behavior.

**Agent runtime policy:**

- **non-final response** → integrated into context, **no inference**
- **final response** → integrated into context, **inference triggered**

Other runtime kinds may choose differently; the policy belongs to each runtime, not
to the contract.

> Note: an earlier draft of this section recorded this as a global rule that non-final
> responses do nothing but update request state. Both parts were wrong — it is a
> per-runtime policy, and non-final responses **do** enter the agent's context. They
> only skip inference.

### Open questions

1. **Does a dependency unblock on a non-final response?** — **DECIDED: on close, not
   on success. BUILT.** Closing is carried by an update whose type is *close*; any
   close update closes the request, whatever the outcome. A dependency therefore
   releases when its request closes, so `depends_on` means "that work is over", not
   "that work succeeded" — a dependent gets to see a failure rather than waiting
   behind it forever.

   Two status sets now exist in
   [runtime_request.py](src/aiix/runtime/runtime_request.py).
   `CLOSED_REQUEST_STATUSES` is `{succeeded, failed}` — reached by a close report, and
   what `ready()` and `mark_dispatched()` gate on.
   `TERMINAL_REQUEST_STATUSES` adds `cancelled`, which is terminal but **not** a
   close: no report ever arrived and the work may never have run, so cancellation
   still cascades to dependents while failure no longer does.

   The consequence worth naming: `respond(final=True, success=False)` no longer
   cancels dependents. Nothing exercises it yet — the only live `depends_on` user is
   the agent's parallel tool loop, which plans independent groups with no dependencies
   ([agent.py](src/aiix/runtime/agent.py)) — so the behaviour change lands before its
   first consumer rather than under one.
2. **How many responses are retained?** Keeping every non-final response is
   unbounded. Recommended: retain the latest non-final plus the final, unless a
   consumer needs full history.
3. **Where does `stream.chunk` sit?** Tool stdout/stderr already has its own plane
   for volume reasons. Streaming output should probably stay there rather than being
   modelled as a sequence of non-final responses — but the boundary should be stated
   explicitly so it is not decided twice.

---

## G4. Runtime status vocabulary — **DECIDED**

Seven statuses replace the current eleven
([models.py:12](src/aiix/domain/models.py:12)):

| Status | Meaning |
| --- | --- |
| `starting` | the Orchestrator has begun initializing the runtime; not yet started |
| `idle` | alive, no active work |
| `running` | alive, working (formerly "busy") |
| `terminating` | a terminate request has been sent; the Orchestrator holds this until the runtime actually stops (renamed from `cancelling`) |
| `terminated` | the runtime has stopped |
| `lost` | tracking of the runtime was lost |
| `error` | something is wrong with the runtime itself |

**Removed:** `succeeded`, `failed`, `cancelled` (confused with the request handshake),
`created` (no unique meaning), and `waiting` / `blocked` (never assigned to a runtime
record — dead today).

### The principle that makes this work

**Runtime status describes the runtime. Work outcome lives in the response.**

This is why dropping `succeeded` / `failed` / `cancelled` is correct rather than lossy.
A one-shot runtime that finishes becomes `terminated` regardless of how the work went;
whether the work succeeded or failed is carried by the **final response**, which is
where a requester should look for it anyway. Previously these were conflated, which is
why the earlier `idle`/`busy`/`error` proposal had nowhere to put `succeeded`.

**Consequence:** the shell job *manifest* has its own status vocabulary
(`SHELL_JOB_TERMINAL_STATUSES = {succeeded, failed, cancelled, lost}`,
[shell_execution.py:35](src/aiix/runtime/shell_execution.py:35)) describing the **job**,
not the runtime. That vocabulary should **not** be renamed to match — it describes work
outcome, and becomes the final response payload. Keeping the two separate is the point.

### Invariant: `lost` is a record status only

**A live runtime never holds `lost`.** It is assigned only by the Orchestrator, to a
durable *record*, for a runtime it cannot or will not reconstruct. If reconstruction
fails, the runtime is not created at all — the record is marked `lost` and a final
`lost` response is emitted (see G8).

This is enforceable and worth a test: no `RuntimeObject` transition may produce `lost`.

**One existing violation.** `check_status` transitions a *live* runtime to `lost` when
the wrapper believes it is active but no worker thread is alive
([runtime_object.py:199-203](src/aiix/runtime/runtime_object.py:199)):

```python
if self.record.status in self._ACTIVE_STATUSES and not alive:
    # wrapper state and worker liveness diverged unexpectedly
    self._transition_locked("lost")
```

**Proposed:** use `terminated`. The worker is gone, so the runtime has stopped; why it
stopped is not the status's job — the same principle that removed `succeeded` /
`failed`. Longer term this is a natural `error` case (a runtime that died
unexpectedly is exactly what a recovery mechanism would act on), but `error` is
postponed and must not be assigned yet.

The other assignment site is already correct: startup reconciliation marks orphaned
*records* `lost` ([runtime_registry.py:102-108](src/aiix/runtime/runtime_registry.py:102)),
which is precisely the record-only usage this invariant describes.

### The handshake carries the runtime's current status

When a runtime accepts or rejects a request, the handshake also reports the runtime's
status at that moment, so the requester can tell what acceptance means:

- accepted + `idle` → the request will be executed now
- accepted + `running` or `starting` → the request is queued behind existing work

**This subsumes G9.** `signal.busy` exists today only to say "the target was busy so
the turn did not start". Under D1 a busy runtime accepts, and the status on the
handshake conveys the same information without a separate event or a separate
outcome. Remove `signal.busy` rather than redefining it.

### Code affected

- `RUNTIME_STATUSES` ([models.py:12](src/aiix/domain/models.py:12))
- `_ACTIVE_STATUSES` / `_TERMINAL_STATUSES`
  ([runtime_object.py:137-138](src/aiix/runtime/runtime_object.py:137)) and every
  `_transition_locked(...)` call site
- `_mark_lost` / `_sync_terminal_runtime` in `shell_execution.py`, which currently
  write job-outcome words into the runtime record
- `terminating` is now set by the **Orchestrator** when it sends the terminate
  request; today `cancelling` is set by the `RuntimeObject` itself in `request_cancel`
  ([runtime_object.py:438](src/aiix/runtime/runtime_object.py:438)). Small ownership
  shift, but it changes who writes the status.

### `error` is a placeholder — **POSTPONED, do not design around it**

`error` is reserved for a **runtime recovery mechanism that has not been designed yet**.
Its semantics are deliberately undecided until that work happens.

Implementation guidance until then:

- keep `error` in the vocabulary
- **assign it nowhere** — no transition should produce it yet
- **depend on it nowhere** — do not classify it as terminal or non-terminal, and do not
  branch on it in admission, scheduling, or frontend rendering

Questions it will need to answer when recovery is designed: is a runtime in `error`
dead (making it `terminated` with a reason) or alive but broken (needing `error` →
`idle` on recovery, `error` → `terminating` on giving up)? And may a runtime in `error`
still accept requests? Deciding these early would constrain the recovery design for no
benefit.

---


## G6. Who creates a runtime when no receiver exists — **unverified**

The described flow has the *Orchestrator* discover that no runtime can receive a
request and create one. Currently the tool implementation creates it: the shell and
delegate tools execute in the orchestrator-side tool registry and call
`ShellExecution.start()` / `SubagentService.start()`, which construct the
`RuntimeObject`.

The effect may already be equivalent, since the tool runs on the orchestrator side.
Needs tracing to determine whether this is a genuine structural difference or only a
difference in where the constructor call sits.

---

## G7. Append-without-inference is now required, and has no safe home — **confirmed**

**Severity: medium.** Upgraded from doc-only: D1 gives this a concrete consumer.

`docs/event-communication-contract.md` §6.3.1 states there is "deliberately no
append-without-inference form for a standalone message", justified by the write
racing the agent's turn. That was written when nothing needed the capability.

**D1 now requires it.** The agent runtime's policy is that a non-final response is
integrated into context *without* triggering inference. That is exactly
append-without-inference, and it is no longer hypothetical.

The claim of impossibility was overstated in any case. A safe form exists: a
session-level pending-input queue drained at the top of the next turn, the same safe
checkpoint `apply_pending_instructions` already uses. The real blocker is that the
mailbox is scoped to an *operation* — `queue_instruction` raises when the runtime is
idle ([runtime_object.py:372](src/aiix/runtime/runtime_object.py:372)) — so there is
nowhere to park content that is not starting a turn.

Note this is the same operation-scoped mailbox limitation that D1 removes for
admission. One runtime-level inbox that accepts whether idle or busy serves both:
requests waiting for a safe point, and context waiting for the next turn.

**Proposed fix.** Build the runtime-level inbox as part of D1, then reword §6.3.1 to
state the real constraint rather than an impossibility.

Historical note: during the earlier `trigger_inference` discussion this capability was
declined for lack of a use case. That reasoning is now superseded — but the *other*
half of that decision still stands: the policy belongs to the receiving runtime, not
to a field on the request.

---

## D2. The interface is a port, not a runtime — **DECIDED**

**Superseded an earlier decision in this file that made the frontend a runtime.** That
is withdrawn.

The interface gets an **ID so it can be addressed**, and nothing more. Think of it as a
port: an endpoint messages are routed to, not an object the Orchestrator owns, starts,
terminates, or tracks a lifecycle status for.

Explicitly **not** implied by having an ID:

- no entry in `RUNTIME_KINDS`
- no runtime status (`idle` / `running` / `terminating` / …)
- no `RuntimeObject` wrapper or worker thread
- no `RuntimeRecord` persistence

The interface format is deliberately **not constrained** — assign an ID for
communication and leave its shape open. The one caution: it should not carry the
`runtime_` prefix, since that would imply exactly the runtime-ness this decision
rejects.

### The tool-confirmation simplification still holds

This does **not** depend on the interface being a runtime — only on it being
addressable.

`ToolConfirmationBroker` exists to *"own pending interactions and wake paused agent
workers by signature"*
([tool_confirmation.py:25](src/aiix/orchestration/tool_confirmation.py:25)) — a bespoke
channel for asking the user something and blocking until an answer arrives.

With an addressable interface, that becomes a request with a deferred response: the
Orchestrator files a confirmation request to the interface port, receives `accepted`,
and later a final response carrying the decision. The pending entry lives with the
*requester* per D1, so the port itself tracks nothing. The broker's reason for existing
dissolves and `request.tool.confirm` stops being a special inbound event.

### Port lifecycle is still needed — but it is not runtime lifecycle

A port opens and closes. That is not a status vocabulary, but the Orchestrator must
still notice a close, because D1 requires that open requests targeting a closed port be
resolved with synthesized final responses. Otherwise a disconnecting frontend leaks
open requests.

This was previously going to come free from runtime termination. It now needs an
explicit port-close hook.

### Multiple interfaces

Distinct IDs allow several interfaces (CLI, TUI, a future web client) to attach at
once. See D3 for routing.

---

## D5. The session context is the only request book — **DECIDED**

A request needs no response, and nothing "closes" it. How a runtime handles a request
is decided case by case. For an agent requesting background work:

- the request is recorded in the **session context** under its `signature_id`;
- the runtime that takes the job reports back when it **starts**, which updates that
  record and does **not** infer;
- a later report carrying real content **does** infer;
- whether the work finished is self-evident from the reported content — nothing tracks
  a closed/open flag.

**There is no book other than the session context.** All logic deciding whether to
infer lives inside the agent runtime.

### `AgentUpdateType` — the agent's input vocabulary

A reporting runtime chooses from a closed set the agent runtime owns, which is how it
says whether an update deserves attention:

| Member | Wire | Wakes the model |
| --- | --- | --- |
| `UPDATE` | `update` | yes |
| `STATUS_UPDATE` | `status_update` | no |

Marked on the enum member itself (`.warrants_inference`), so a new kind cannot be added
without deciding its effect. Implemented in `src/aiix/runtime/agent_update.py`.

Note this names the *effect* rather than the fact — a shift from "the receiver decides"
toward "the sender picks from the receiver's menu". Deliberate; what an update is
*about* still travels in the package data.

### `RuntimeRequestController` stays

An earlier draft of this section said the session context replaced it. **That was
wrong.** The controller owns request *dependencies* — `depends_on` / `ready()`, the
"two requests filed together but ordered" case that motivated the requester-side
scheduler in the first place. The session context records what was requested; only the
controller knows what may run yet. Both exist.

### Closing a request: `RequestResponse`

A reporting runtime calls `runtime.update(data: RequestResponse)`:

```json
{
  "signature_id": "<the requester's request this answers>",
  "reporter_signature_id": "<the reporter's key for the work>",
  "stage": "update" | "close",
  "content": { }
}
```

**No runtime identifiers cross the wire.** Both ends already hold the other's: the
requester records who it dispatched to (`RuntimeRequest.target_runtime_id`, set at
`mark_dispatched`), and the reporter records who asked. A report only says *which* work
it concerns.

It names **two** signatures because work is identified by `runtime_id` +
`signature_id` on each side — the requester's, so it knows what is being answered, and
the reporter's, so the requester can name that job when it later changes or cancels it.

### What goes into context

There is **no separate pending-request record**. Every request gets a status update from
whatever runs it, and that update enters the transcript as readable text — *"request
started at &lt;runtime_id&gt; …"*. The transcript is the record, and this is the general
principle for what belongs in context: the agent learns what happened to its requests by
being told, not by consulting a side table.

`stage` is the single item deciding whether the request closes:

| Stage | Meaning |
| --- | --- |
| `update` | more is coming; the request stays open |
| `close` | the last report for this request; it closes |

This restores closure without putting it in the transport: the *package content*
carries the stage, and the receiving runtime acts on it. `port.send` still returns only
an admission outcome.

**Keep `stage` and `AgentUpdateType` separate.** They answer different questions and
only look collinear in today's two cases:

- `stage` → book keeping: does this request close?
- `AgentUpdateType` → attention: does the model wake?

A job reporting that it started is `stage=update` + `STATUS_UPDATE`; its result is
`stage=close` + `UPDATE`. But a long job could close with nothing worth reading, or
send a mid-flight update that genuinely needs attention. Collapsing them would re-merge
"the work ended" with "the agent should think about it" — the exact conflation the
runtime status vocabulary was cleaned up to remove (G4).

**Open:** `runtime_id` reads as the *reporting* runtime (the job or subagent), since the
requester is already implied by `signature_id`. Worth confirming — and note that per
D4 a sender does not supply routing identifiers, so this field is content the agent can
use (which job finished), not an address.

**Supersedes:** D1's handshake → non-final → final lifecycle, and the transport-level
`final` flag. `RuntimeResult.final` and the agent's `deferred_signatures` are retired by
`stage`.

---

## D4. Ports are the communication primitive — **DECIDED** (source: `communication_system.md`)

Runtimes communicate by asking the Orchestrator for a **port** to a target. A port is a
pipe, not an object the sender owns:

- `port.status()` — whether the port is still valid
- `port.send(package)` — deliver, returning an admission outcome

Package contract:

```json
{"name": "<what the target should parse this as>", "data": { }}
```

Acquisition, both Orchestrator-owned:

- `orchestrator.io.get_port(runtime_id | interface_id)` — a port to one known target
- `orchestrator.io.get_any_port(runtime_type)` — a port to any runtime of that type,
  **creating one if none is registered**

Every send passes through the Orchestrator, which is what lets it observe all traffic.

### The conduit is bound, not addressed — **BUILT**

A runtime is never handed `OrchestratorIO`. It receives
`orchestrator.io.for_runtime(runtime_id)`, a `RuntimeConduit` fixed to its own
identity, and calls `get_any_port(kind)` with no routing context of its own
([ports.py](src/aiix/orchestration/ports.py)). The session a capability lookup
resolves within is derived from the asking runtime's registry record.

The earlier signature was `get_any_port(kind, session_id)`. Routing context that the
caller supplies is routing context the caller can forge: a runtime that can name the
session can reach a capability inside someone else's. Deriving it removes the
parameter and the class of mistake with it.

**Removing the parameter is not enough on its own.** With routing keyed on
`source_runtime_id` instead, the forgeable field is merely renamed — a caller naming
another runtime gets that runtime's conduit and lands in its session. So the conduit
is **held, not looked up**:

- `RuntimeRegistry` takes a `conduit_factory` and mints each runtime's conduit at
  creation, bound to the id it just assigned.
- `RuntimeObject.conduit` holds it; every `RuntimeOperationContext` carries it.
- A module routes through `context.conduit`. Because the wrapper manufactures the
  context, a module has nothing to name but the capability it wants.
- `RuntimeToolGateway` holds no routing at all: `execute(..., conduit=...)` takes the
  caller's conduit. `ToolExecRequest.source_runtime_id` survives as a *label* — used
  for session-config lookup and correlation — and routes nothing.

A composition built without a `conduit_factory` produces runtimes that hold no
conduit and can reach no one, which is what a read-only diagnostic build wants.

### What this resolves

**G6 is answered.** `get_any_port` is the mechanism by which the Orchestrator creates a
runtime because none can receive the request. No longer unverified.

**G5 becomes well-defined.** The earlier objection was that `ShellExecution` is
factory-shaped, so wrapping it in a work-executing `RuntimeObject` was a category
error. Ports dissolve that: the *Orchestrator* is the factory, and the service becomes
a runtime **type** that receives `{"name": "shell_job", …}` packages. The objection is
withdrawn.

**G2 is answered.** Ports replace both channels — the `request.tool.exec` bus event and
the direct background-result callable.

### What it changes about the response model

The draft relaxes request/response pairing: `send` returns only an admission outcome,
and an update is another send carrying the same signature. **Finality is therefore not
a transport property.** This is consistent with the standing principle that a sender
states facts and a receiver decides policy.

**Open — proposed, not yet ratified.** D1, and the built behavior of Phases 3 and 4,
depend on *something* closing a request: it is what keeps `pending_requests` honest and
what the startup orphan sweep keys on. Removing finality from the transport without a
replacement re-opens G1 (leaked requests) and strands G8.

Proposal: the **package content** carries the completion marker, and the requester's
book keeper interprets it — `data.final`, passed through to
`RuntimeRequestController.respond(final=…)`. Transport stays dumb; the receiving
runtime still decides what the fact means. This preserves everything already built.

### Open questions

1. **`port.send` outcomes.** The draft lists `accepted | unknown_data`. Capacity and
   lifecycle rejection must also be representable — a full inbox, a closed target —
   or backpressure disappears. Proposed:
   `accepted | rejected | invalid_target | unknown_data`.
2. **What `name` denotes.** The draft uses it inconsistently — `"request"` in one
   example, `"shell_job"` in others. Reads as *topic/handler*, with initial-vs-update
   distinguished by whether the signature is already known. Needs confirming, since it
   is the field every receiver dispatches on.
3. The source draft ends mid-sentence ("in case runtime module is"), presumably
   "busy" — which matches the runtime-level inbox already built.

### Already built to match

The runtime-level inbox that accepts idle or busy, the wake on `send`, the
signature-keyed book keeper, and the activity recorder all exist. The recorder taps the
event bus today and should move to the port layer, where the draft places it.

---

## D3. Targeted port delivery; developer mode records to JSON — **DECIDED**

Messages are delivered to the **port they are addressed to**.

Developer mode is an Orchestrator-level activity recorder that writes directly into the
workspace. It does **not** use the queue or the ports, and there is **no toggle
request** — it is controlled by config, and the destination is derived from the
workspace rather than supplied by a caller.

**Consequence: the output plane can be deleted outright.** An earlier version of this
decision kept the output bus alive as a developer-mode tap. Recording straight to disk
removes that reason, so nothing needs `emit` / `poll_output` / `drain_output`
([event_bus.py:148-196](src/aiix/orchestration/event_bus.py:148)) once ports carry
delivery. The bus keeps only its inbound planes.

### Correction to the premise: today is not broadcast

The output plane is a single `queue.Queue` drained by `poll_output` / `drain_output`
([event_bus.py:71,180](src/aiix/orchestration/event_bus.py:180)). `get()` removes the
item, so it is **single-consumer**, not fan-out — every event lands in one undirected
queue that one frontend drains.

The practical consequence: **multiple interfaces cannot work today at all.** Two
frontends draining the same queue would steal each other's events. Port addressing is
what makes multi-interface possible, not merely tidier.

### The recorder must be passive, never an alternative path

The main risk in this change. Do **not** write:

```python
if develop_mode:
    record_and_deliver(event)   # dev path
else:
    port.deliver(event)         # normal path
```

That is two delivery mechanisms, and bugs would reproduce in only one mode — meaning
developer mode debugs a different system than the one that runs.

Always:

```python
port.deliver(event)             # the only delivery path, always
if develop_mode:
    recorder.record(event)      # passive observation, no effect on delivery
```

### Location: a directory in the workspace

The workspace root is the `.aiix` folder, laid out by `FilesystemLayout`
([filesystem.py:24-54](src/aiix/storage/filesystem.py:24)) as `sessions/`,
`profiles/`, `memories/`, `runtimes/`, `temp/`.

Add a sibling — **`dev_act_records_dir = root / "dev_act_records"`** — and include it in
`ensure_exists()`. The attribute name follows the existing `*_dir` convention
(`sessions_dir`, `temp_dir`, …).

Write one file per process run, e.g. `dev_act_records/<timestamp>.jsonl`. That sidesteps
the append-vs-truncate question entirely — no run ever writes over another's recording.

### No toggle request

`develop_mode` already exists as a config key
(`src/aiix_interface/default_config.json`, read in `src/aiix_interface/config.py`, used
by `src/aiix_cli/app.py`). It is the only control.

This removes two problems the request-based version had: an untrusted filesystem path
arriving from an interface, and two independent switches for one behavior.

**Accepted limitation:** recording is decided at startup, so turning it on means
restarting with the flag set. Reasonable for a debugging tool, but it is a real
consequence of dropping the request — worth being a deliberate choice rather than a
surprise.

### New concern: retention

Recordings accumulate, and one file per run with stream chunks included will grow
quickly. `temp/` already has a retention story (`RuntimeRetentionManager` with a
configurable policy); `dev_act_records/` needs one too, or developer mode slowly fills
the workspace.

This is the one new problem introduced by writing to a fixed location instead of a
caller-supplied path.

### Format: JSON Lines, not a single JSON document

A single JSON array cannot be appended to incrementally — it needs either buffering the
whole session in memory or rewriting the file on every event. With stream chunks in the
recording, buffering is unbounded.

**Use JSON Lines: one JSON object per line.** Append-only, crash-safe (a truncated tail
loses one line, not the file), streamable, and each line independently parseable.
`Event.to_dict()` already produces the per-event shape
([event_contract.py:556](src/aiix/orchestration/event_contract.py:556)).

### It records both directions

"All activity" means inbound requests and outbound responses, plus internal routing
decisions. The old output plane was outbound-only, so this is not that plane behind a
flag.

### Required: redaction

A blanket recorder captures `request.secret.set`, whose payload carries the raw
credential (`SecretSet.value`). The contract is careful never to put secret values in
status payloads, and writing inbound requests verbatim bypasses that care — now onto
disk, where it persists.

**Developer mode must redact secrets, or enabling it leaks credentials into a file.**
This has to land with the recorder, not after it.

### Do not block the Orchestrator on disk I/O

Recording sits next to the hot path, and stream chunks are the highest-volume payload.
Writing each event synchronously would put disk latency into dispatch. Use a buffered
writer on its own thread so recording can never slow or stall the Orchestrator, and so
a slow or full disk degrades the recording rather than the system.

### Routing rule

- **Request responses** → the originating port only.
- **Session-scoped events** → every port attached to that session.

### `RenderNotice` should leave the bus entirely

`RenderNotice` is explicitly *not* part of the contract — it is "the frontend talking to
its own renderer" ([event_bus.py:44-56](src/aiix/orchestration/event_bus.py:44)). It
rides the output queue only so the single consumer keeps it ordered with real events.

Once each interface has its own port and its own renderer, frontend-local chrome is
purely local and does not belong on the bus at all. Remove it as part of this work.

### Ordering

The output queue's single consumer is what currently preserves stream-chunk order
([event_contract.py:526-540](src/aiix/orchestration/event_contract.py:526)). Per-port
delivery must preserve ordering **per port** — straightforward with one queue per port,
but it must be explicit rather than inherited by accident.

### Existing hook

`develop_mode` already exists as a config key
(`src/aiix_interface/default_config.json`, read in `src/aiix_interface/config.py`, used
by `src/aiix_cli/app.py`), so the flag has a home.

---

## G8. Open requests are transient; the work they track is durable — **confirmed**

**Severity: high.** Not previously recorded. Blocks D1.

`RuntimeRequestController` is explicitly transient — *"Responses are transient and are
never copied into `RuntimeRecord`"*
([runtime_request.py:29](src/aiix/runtime/runtime_request.py:29)) — and lives in
memory on the `RuntimeObject`.

But the work it would track **outlives the process**. A detached shell job writes a
durable manifest, survives restart, and is reconciled at startup. After a restart the
job is still running and will still report, but the agent's pending request for it no
longer exists anywhere.

Under today's design this is invisible, because the request is forgotten at end of
turn regardless (G1). Once requests genuinely stay open until a final response, the
hole is real: a restart silently drops every outstanding request while the work keeps
running, and the eventual final response has nothing to resolve.

### DECIDED: reconstruct at startup

Rebuild the supervising runtime during startup reconciliation. Do not persist
`RuntimeRequestController`.

- **Job still alive** → reattach and monitor it again.
- **Job gone** → emit a **final** response carrying the collected status, with stdout
  and stderr recovered from the workspace, explicitly noting that tracking was lost.

**Most of this already exists.** `prepare_startup_recovery`
([shell_execution.py:210-255](src/aiix/runtime/shell_execution.py:210)) already
branches exactly this way:

| Case | Existing behavior |
| --- | --- |
| finished while down | terminal manifest or `result.json` → `_persist_completion_notification` → delivered at startup |
| still alive | supervisor PID alive + fresh heartbeat → `_recoverable` → `reattach_recovered_jobs()` |
| supervisor died | `_mark_lost(...)`, which also persists a completion notification |

`lost` already exists in both `RUNTIME_STATUSES` and `SHELL_JOB_TERMINAL_STATUSES`, so
**no new status is required** for the supervisor-died case.
`_format_completion_notification` already tails stdout and stderr from the job
directory, so a lost job's report already carries its captured output.

**The only new work is the request side:** re-open the pending request entry during
the same reconciliation pass, so the final response has something to resolve. The
pass already reads `session_id`, `source_runtime_id` and `signature` from the
manifest.

### DECIDED: job directory gone → respond `lost`, nothing further

Recovery is driven by globbing `*/job.json`. If retention or cleanup removed the job
directory there is no manifest to scan, so nothing on the manifest side can report it.
Left alone, the request stays open forever — the exact leak D1 aims to prevent.

Detection must therefore come from the requester side: reconstruct pending requests
from the durable **runtime records** (held by the runtime repository, independent of
the job directory), then cross-check against manifests. A request whose runtime record
exists but whose job directory does not is unrecoverable.

**The runtime restart fails: do not create the runtime at all.** Mark the record `lost`
and emit a final `lost` response. No new status — the existing `lost` covers it.

Do not construct a `RuntimeObject` just to terminate it immediately, and do not attempt
to gather stdout, stderr, or a diagnostic; there is nothing to read and the response
should not imply otherwise. The response carries the job ID, the `lost` outcome, and a
note that tracking was lost.

This makes `lost` mean "the outcome of this work is unknowable", whether because the
supervisor died or because its artifacts are gone. The distinction between those two
causes is not worth a separate status.

See the `lost` invariant in G4: this is the only kind of place `lost` is ever
assigned.

---

## G9. `signal.busy` — **RESOLVED by G4**

Removed, not redefined. Under D1 a busy runtime accepts, and per G4 the handshake
carries the runtime's current status — so "accepted + `running`" conveys what
`signal.busy` used to, without a separate event or a separate outcome.

Check frontend handling when removing it: CLI and TUI both branch on this today.

---

## G10. Remove `signal` / `info`; one request/response system — **DECIDED**

**Severity: high. Largest single change in this file.**

`signal.*` and `info.*` are removed. All outbound traffic becomes responses to
requests, with `final: true/false` as the only intermediate/terminal distinction. The
frontend becomes an ordinary requester rather than a subscriber to a separate event
vocabulary. Additional runtime-to-runtime communication kinds may be added later, but
they ride the same request/response system.

The frontend must be adapted to this frame as part of the work — this is not a
backend-only change.

### Scope

Every `signal.*` and `info.*` member of `EventType`
([event_contract.py:62-95](src/aiix/orchestration/event_contract.py:62)) needs a
disposition. They fall into three groups, and each needs a different answer:

1. **Request-scoped progress** — `run.status`, `agent.inference`, `agent.message`,
   `tool.*`, `subagent.*`. These map cleanly onto non-final responses to the request
   that caused them.
2. **Request-scoped results** — `info.run.response`, `info.session.catalog`,
   `info.session.resumed`, `info.runtime.catalog`, `info.runtime.status`. These become
   final responses.
3. **Apparently unsolicited** — `signal.runtime.updated`, `signal.session.updated`,
   `stream.chunk`. **RESOLVED: these fold in too** (see below). No separate
   notification channel is needed.

### Group 3 resolved: nothing is genuinely spontaneous

Every outbound event in the current catalog has an identifiable originating request:

| Event | Originating request | Kind |
| --- | --- | --- |
| `workspace.status` | `request.workspace.init` | final |
| `backend.status` | `request.backend.status_check` | final |
| `secret.status` | `request.secret.status` / `.set` | final |
| `session.status` | `request.session.create` / `.stop` | final |
| `session.catalog` | `request.session.list` | final |
| `session.resumed` | `request.session.resume` | final |
| `runtime.catalog` | `request.runtime.list` | final |
| `runtime.status` | `request.runtime.status` | final |
| `run.status`, `agent.inference`, `agent.message`, `tool.*`, `subagent.*` | `request.run.message` | non-final |
| `run.response` | `request.run.message` | **final** |
| `session.updated` (rename, usage, model) | `request.run.message` that caused it | non-final |
| `runtime.updated` | `request.runtime.subscribe` | non-final |
| `stream.chunk` | `request.tool.exec` | see carve-out |

Two patterns cover the apparently-unsolicited cases:

- **Subscription requests** — `request.runtime.subscribe` already exists. A
  subscription is simply a long-lived request: many non-final responses, closed by a
  final response when unsubscribed. This maps exactly with no new machinery.
- **Consequence responses** — a backend-initiated rename is a *consequence of the turn
  that triggered it*, so it is a non-final response to that `request.run.message`.
  A user-initiated rename is an ordinary request with its own response.

### Carve-out: `stream.chunk` is an attached stream, not a response sequence

Chunks are correlated to a request but must **not** be modelled as individual
responses. `stream.chunk` is documented as the highest-volume payload, deliberately
carrying no per-chunk headers
([event_contract.py:526-540](src/aiix/orchestration/event_contract.py:526)). Turning
each chunk into a tracked response would add per-response bookkeeping to the hottest
path, and the retention rule that suits ordinary responses (keep the latest) is exactly
wrong for a stream, where order and completeness are the point.

Model it as **a stream attached to a request**, keyed by the request, with its own
ordering guarantees — not as a sequence of non-final responses.

### This also settles D1 open question 2 (retention)

The subscription and streaming cases both show that non-final responses must be
**delivered, not accumulated**. An unbounded subscription would otherwise grow without
limit.

Rule: the controller tracks a request's open/closed state and retains only the latest
non-final response for inspection. Each non-final response is handed to the receiver as
it arrives and is not buffered.

### DECIDED: the frontend registers as a runtime

The frontend is a participant, so it registers with the Orchestrator as a runtime with
its own distinguishable ID. See D2.

### Consumers to adapt

`src/aiix_cli/renderer.py`, `src/aiix_tui/app.py`, `src/aiix_interface/protocol.py`,
and the handshake events (`accepted` / `busy` / `error`) — see G9, which this
decision largely subsumes.

---

## G5. Convert `ShellExecution` and `SubagentService` into runtimes — **DECIDED**

`ShellExecution` and `SubagentService` become `RuntimeObject`s rather than services
that construct them. Each reaches everything else through the Orchestrator instead of
holding `session_service` / `runtime_registry` references directly.

Note the interaction with D1: once these are runtimes, "the Orchestrator creates a
runtime because none can receive the request" (G6) becomes the literal mechanism
rather than a description of where a constructor call sits.

### `shell_command` serves two runtimes — **DECIDED: one tool, routed on `mode`**

`shell_command` stays a single tool. Its `mode: foreground | job` argument
([shell_tool.py:35](src/aiix/runtime/shell_tool.py:35)) selects the target: foreground
goes to the standby tool runtime, `job` to a job runtime. The tool surface the model
sees does not change, and the existing `shell_job_status|wait|cancel|read` family
keeps addressing jobs by id.

The consequence is that a tool's target runtime is a **function of the call**, not a
static property of the definition. Phase 5 must therefore route per invocation rather
than binding a runtime kind to a tool name. The rejected alternative — splitting into
`shell_command` / `shell_job`, one runtime each — buys a static binding at the cost of
a tool-surface change the model sees.

---

## G11. `RuntimeObject` start/terminate not audited — **unverified**

**Severity: low.**

Point 1 of the target architecture (start / terminate) has not been checked against
the implementation. Termination machinery clearly exists — `request_cancel`, a
`_closed` flag, `_TERMINAL_STATUSES`, and module `close` delegation
([runtime_object.py:431-465, 594-598](src/aiix/runtime/runtime_object.py:431)) — but
no audit was done of whether start/terminate is uniform across runtime kinds, or
whether one-shot and persistent runtimes differ in ways that matter.

Recorded so the remaining feature of point 1 is not assumed complete.
