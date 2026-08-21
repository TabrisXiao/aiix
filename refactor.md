# aiix refactor keeper

**The authoritative record for this refactor. Read it before changing the runtime or
communication model.** It supersedes older text in `docs/` wherever they disagree.

Branch `dev/0.1.0`. The model being built: runtimes talk only through the Orchestrator,
using **ports**; requests are tracked by the requesting runtime; background work reports
back rather than being polled.

This file holds the *decisions* and the reasoning that produced them. Its companion,
**`updates.md`**, holds what has actually changed in the code and why, item by item —
read that before touching ports, runtime kinds, requests, shell jobs, subagents, the
interface, turn execution, startup recovery, the output plane, or developer mode.

The file began as a list of divergences to record rather than schedule. It is no longer
only that: many entries have since been built. Each carries its confidence marker, and
those that have landed say so.

- **confirmed** — traced in code, evidence cited
- **decision** — not a defect; an architectural choice that needs to be made
- **unverified** — suspected, needs tracing before acting
- **BUILT** — decided *and* implemented; `updates.md` carries the implementation notes

Findings are numbered `G*`, decisions `D*`. A `DECIDED` entry is closed to
re-litigation; reopen one only with a reason recorded here.

**Where the refactor stands.** Every `G*`/`D*` entry is built, resolved, withdrawn, or
explicitly deferred. `G11` is audited: start is uniform, terminate is implicit for
one-shot kinds, and the one question it raised — whether to reap a one-shot that never
receives work — is decided: no backstop, per-site disposal is enough.

Some entries turned out not to be work at all, and are recorded in place rather than
deleted, because their one-line summaries read as actionable and would be picked up
again: `G8`'s single-walk unification (its constraints were already met; only a test was
missing) and `G8`'s query cleanup (its premise did not survive tracing — what *was*
missing is that queries did not route, which is now fixed). `D7`'s addressing boundary
was built and then removed for the same kind of reason.

Deliberately deferred, unchanged: the `signal.*` / `info.*` rename. Do not pick it up
because it is the last unticked box.

Recorded but outside this refactor: the shell tool has **no working-directory
confinement** — `working_directory` is model-supplied and nothing checks it against the
workspace. It is the real isolation question and needs its own decision.

---

## Target architecture

Every component (agent, subagent, shell executor, future modules) runs
independently, thread-like. Each is wrapped in a `RuntimeObject` that provides the
thread-like behavior and is the only channel to the outside.

`RuntimeObject`s **never talk to each other directly**. A runtime holds no reference to
another; it asks the Orchestrator for a *port* and sends packages through it, so every
send passes through Orchestrator-owned code (`D4`). The event bus is not that conduit —
it carries inbound traffic into the Orchestrator, and nothing else.

There are two kinds of participant, and they are not the same thing:

- **Runtimes** — owned by the Orchestrator, which starts and terminates them and
  tracks their lifecycle status.
- **Ports** — addressable endpoints that are merely routed to. They have an ID so
  messages can reach them, but no lifecycle status and no `RuntimeObject`. The
  interface is a port (see D2).

A `RuntimeObject` must provide:

1. start / terminate
2. status — the vocabulary was settled at 7 values by `G4`, not the three sketched here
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

## G0. The pending-resolution mechanism exists; background work bypasses it — **RESOLVED**

**Resolved.** Background work no longer enters as an unlinked session message. A shell
job's completion is sent as an `update` package carrying
`signature_id=<the requester's>`, `stage=RequestStage.CLOSE` and
`reporter_signature_id=<the job runtime>` (`Orchestrator._submit_background_result`),
and the agent applies it to its own controller with `request_controller.respond(...)`.
Subagents report the same way. `RuntimeInput` — the type the bypass ran through — no
longer exists anywhere in `src/`.

The finding below is kept as written, because the two-paths analysis is what produced
`D1` and `D5`.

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

## G1. Requests are closed at acceptance, never held pending — **RESOLVED**

**Resolved.** A tool result that only *starts* background work no longer closes its
request: the agent tracks `deferred_signatures` and responds `final=not deferred`, so
the request stays open until the real close report arrives. Acceptance and completion
are two responses to one request, which is what `D1` describes.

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

## G2 (original finding, kept as history) — **RESOLVED above**

Retained only so the reasoning that produced the fix is readable. Read `G2` above for
what is true now; nothing here is outstanding.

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

## G3. `RuntimeInput` is misnamed — **RESOLVED (the type is gone)**

Superseded by `G0`, and then removed outright: `RuntimeInput` does not exist in `src/`.
Background work reports as an `update` package naming the request it concerns, so there
is no longer a type that pretends a completion is fresh input.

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
2. **How many responses are retained? — ANSWERED by `G10`.** Non-final responses are
   **delivered, not accumulated**: the controller tracks a request's open/closed state
   and retains only the latest non-final response for inspection. Each is handed to the
   receiver as it arrives and is not buffered. The subscription and streaming cases are
   what force this — an unbounded subscription would otherwise grow without limit.
3. **Where does `stream.chunk` sit? — ANSWERED by `G10`.** It is **a stream attached to
   a request**, keyed by the request, with its own ordering guarantees — not a sequence
   of tracked non-final responses. Per-response bookkeeping on the hottest path is the
   wrong cost, and "keep the latest" is exactly wrong for a stream where order and
   completeness are the point. Ordering now comes from the receiving frontend's own
   inbox having a single consumer (`D3`), not from a shared plane.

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


## G6. Who creates a runtime when no receiver exists — **RESOLVED**

**Resolved by `G5`/`D4`.** The tool no longer constructs anything. It calls
`conduit.create_runtime("job")` / `("subagent")`, which reaches
`Orchestrator.create_runtime_of_kind` and the factory registered for that kind. The
constructor call now sits with the Orchestrator, which is what the target architecture
described; the finding below records why it was not obvious that this mattered.

The described flow has the *Orchestrator* discover that no runtime can receive a
request and create one. Currently the tool implementation creates it: the shell and
delegate tools execute in the orchestrator-side tool registry and call
`ShellExecution.start()` / `SubagentService.start()`, which construct the
`RuntimeObject`.

The effect may already be equivalent, since the tool runs on the orchestrator side.
Needs tracing to determine whether this is a genuine structural difference or only a
difference in where the constructor call sits.

---

## G7. Append-without-inference is now required, and has no safe home — **RESOLVED**

**Resolved.** It has a home: `AgentUpdateType.STATUS_UPDATE`, whose
`warrants_inference` is `False` on the enum member itself. A reporting runtime chooses
from that closed set, so "record this but do not spend a model call" is stated by the
sender rather than inferred by the receiver.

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

## D2. The interface is a port, not a runtime — **DECIDED, BUILT**

**Superseded an earlier decision in this file that made the frontend a runtime.** That
is withdrawn (see the withdrawal note under `G10`).

Built, tool-confirmation simplification included.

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

### The tool-confirmation simplification still holds — **BUILT**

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

**Built.** `ToolConfirmationBroker` is deleted. The pending entry lives with the
requester: the agent plans `confirm_<signature>` on its own `RuntimeRequestController`
and parks in `await_response`, and `_handle_tool_confirm` answers it like any other
request. The durable interaction record is the index of what is awaiting a decision —
there is no side table — and `TOOL_CALL_REQUESTED`, already addressed to the frontend
that asked (`D3`), *is* the ask.

The trap it removes goes with it: there is no longer a wake-by-signature channel that
could be instantiated twice, so no configuration in which the turn waits on one broker
while the reply resolves another.

**What the broker did that the controller does not.** Three things had to be re-homed
rather than deleted, and one narrowed:

- *Durable registration* moved to the agent, which already holds `session_service` —
  and is where `D1` says it belongs, since the agent is the one waiting. Still written
  before the ask goes out, so a decision can never arrive for something no record shows
  as pending.
- *Option validation* moved to `_handle_tool_confirm`, which reads the options from the
  durable record.
- *Cancellation* is hooked explicitly on the token. **Cancelling a runtime does not
  cascade into its open requests**, which is the one thing that was assumed and is not
  true: without the hook, interrupting a run leaves the worker parked forever. Found as
  a hang, diagnosed with a thread dump.
- *Stale detection* **narrowed**. The broker kept a 2048-entry ring of resolved
  signatures; the durable record retains exactly one, `last_tool_interaction`. Answering
  the prompt you just answered still reports `stale`; replaying an older one now reports
  `unknown`. Both are refusals and neither reaches a runtime, so the cost is a less
  precise error message in a case that does not arise in practice.

`request.tool.confirm` **remains** an inbound event, contrary to the sketch above. It is
how a frontend says what it decided, and there is no generic "respond to a request"
inbound verb to replace it with. What is gone is the bespoke *channel* behind it, which
was the substance.

### Port lifecycle is still needed — but it is not runtime lifecycle

A port opens and closes. That is not a status vocabulary, but the Orchestrator must
still notice a close, because D1 requires that open requests targeting a closed port be
resolved with synthesized final responses. Otherwise a disconnecting frontend leaks
open requests.

This was previously going to come free from runtime termination. It now needs an
explicit port-close hook.

**Built.** `attach_interface(deliver)` / `detach_interface(id)` exist, and a port to a
detached interface reports `invalid` — the same answer a departed runtime gives, and the
same conclusion follows.

Detaching now also **rejects every pending tool confirmation, once the last frontend is
gone**. That is the D1 half that actually matters here. Most requests correlated to a
departing port block nobody, so dropping the correlation is enough; confirmation is the
exception, because a *runtime* is blocked on a human decision. With nobody attached the
decision can never arrive, and the agent waits forever — the same unbounded wait an
undeliverable response used to cause, and just as invisible: the turn simply never ends.
A rejection is a bad answer; no answer is worse.

While another frontend remains attached the confirmation stays pending, deliberately: it
is addressed to whoever can answer it, not to whoever asked.

Pinned by `_test_last_frontend_leaving_releases_a_paused_agent`, which checks the
*runtime* rather than the client — a detached frontend is addressed by nobody and would
observe nothing either way. Reverting the rescue makes it fail in ten seconds with a
clear message; it was written the other way first, and a regression **hung the run for
five minutes** instead of failing, so the teardown is in a `finally`.

### Multiple interfaces — **BUILT**

Distinct IDs allow several interfaces (CLI, TUI, a future web client) to attach at once,
and each receives on its own inbox, so one cannot steal or interleave another's traffic.
See D3 for routing and the ordering guarantee.

---

## D6. Attaching is a direct call, not a request — **DECIDED, BUILT**

Raised while deleting the output plane, which is what forced it. The handshake was
`request.interface.attach` → `info.interface.attached`, and it only worked because
both directions rode one shared plane: the frontend sent the request and drained the
plane for its own id. With the plane gone the reply has to go *somewhere*, and the
only somewhere is a channel the frontend already holds — which the Orchestrator has no
way of knowing about until the frontend tells it.

**Decision: `Orchestrator.attach_interface(deliver)` is a direct call.** It takes the
frontend's receive channel, registers the endpoint, and returns the assigned id.
Creating a conduit cannot travel over the conduit it creates; this is the same
reasoning that makes `ORCHESTRATOR_TARGET` a fixed string rather than an assigned id.
`request.interface.attach` and the `InterfaceAttach` payload leave `EventType`.

**`info.interface.attached` stays** and is sent through the new port immediately
after registration, so the first thing a frontend receives on its own port is still
the id of that port — and delivering it is what proves the port works before startup
relies on it. It is an announcement, not a reply.

Two alternatives were rejected:

- **Put the channel in the `InterfaceAttach` payload.** Keeps both event types, at the
  cost of a live Python callable inside a typed `Event` — the one thing the bus is
  documented never to carry, because it could not cross a process boundary. A wire
  bridge would have to special-case the only event that cannot be serialised.
- **Drop both event types.** Smallest surface, but it discards the round trip that
  proves the new port delivers, leaving a broken port to show up later as an absence
  of output rather than as a failure at startup.

This does not weaken D2's rule that a frontend cannot name its own identity. It
supplies only *where to reach it*; the Orchestrator still assigns the id, exactly as it
does for a runtime.

---

## D7. A session scopes agent runtimes only — **DECIDED, BUILT**

Five rulings, from the architect, that narrow what a session is. The first two are the
statement; 3–5 under "Resolved" settle how it lands.

1. **No port is ever attached to a session.** Interfaces are workspace-scoped. A
   frontend outlives any one session, so "the ports attached to this session" is not a
   set that exists. This withdraws the second bullet of `D3`'s routing rule.
2. **A session is a scope for *agent* runtimes, and for nothing else.** It is not the
   scope that owns a shell job, a tool runtime, or any other non-agent runtime.

Ruling 1 is settled and needs no further work beyond `D3`. Ruling 2 collides with three
mechanisms that currently use `session_id` on **every** `RuntimeRecord`, whatever its
kind, and each needs a replacement before it can be honoured.

### What session_id does today for non-agent runtimes

- **Teardown.** `stop_session` cancels and joins every runtime whose record carries the
  session id ([runtime_registry.py:383](src/aiix/runtime/runtime_registry.py:383), via
  `list_session`). Without session on a job record, nothing collects a session's jobs
  when it stops.
- **The addressing boundary.** `_port_within_session` resolves a target only when both
  ends are runtimes sharing a session
  ([ports.py](src/aiix/orchestration/ports.py)). It is the one thing stopping a runtime
  from naming a target it was never given. Remove session from non-agent runtimes and
  this check has nothing to compare.
- **Capability resolution.** `get_any_port(kind)` and `create_runtime_of_kind` both
  derive the session from the *asking* runtime's record, deliberately and never from an
  argument, because a caller that could name the session could reach into another one
  ([orchestrator.py:844](src/aiix/orchestration/orchestrator.py:844)).

There is also a direct contradiction in the kind table: `standby_tool` sits in
`SESSION_HOST_RUNTIME_KINDS` — "exactly one of each per session"
([models.py:14](src/aiix/domain/models.py:14)) — which is a non-agent runtime scoped by
session, precisely what ruling 2 forbids.

### The available replacement

`parent_runtime_id` is already on every `RuntimeRecord` and already means "the runtime
this work reports to". Ownership is therefore already recorded, and an ownership tree
rooted at an agent could carry all three jobs above: teardown walks the tree, addressing
is permitted between a runtime and its owner or descendants, and capability resolution
asks the owning agent rather than the session.

The kind table then falls out along the same line, because `subagent` **is** an agent:
session scopes `agent` and `subagent`, and nothing else. `session.agents` being a map of
agents rather than of runtimes already points this way. `job` is scoped to the agent that
owns it; `standby_tool` is scoped to neither — see ruling 5.

### Resolved

3. **`session_id` leaves `RuntimeRecord` for non-agent kinds entirely.** Not kept as
   provenance. Teardown, addressing, and capability resolution must therefore all move
   off session before a job or tool record can lose the field — this is one change, not
   a migration with a compatible middle.
4. **Parentage is the boundary: a runtime may address the runtime it reports to and the
   runtimes it created.** `parent_runtime_id` already records it.
5. **`standby_tool` is one per *orchestrator*, by default** — not per session, and not
   per agent. It is not a session host and not an agent-owned runtime; it is
   orchestrator-level infrastructure with a configurable default cardinality.

### Why 4 and 5 do not contradict each other

An orchestrator-owned tool runtime has no parent, so a parentage boundary would appear
to put it out of every agent's reach. It does not, because the boundary applies to
**naming**, not to reaching:

- `get_any_port(kind)` resolves *by kind* and the Orchestrator picks the instance. The
  caller never supplies an address, so there is nothing to guess and no check needed —
  `_find_for` deliberately routes through the *unscoped* `OrchestratorIO.get_port`
  today, and that is already correct under the new rule.
- `get_port(id)` is the one door where a runtime supplies an address. This is where the
  parentage check belongs, replacing `_port_within_session`.
- `create_runtime(kind)` makes the caller the parent, so addressing the result
  afterwards passes the check by construction.

The three doors already separate "the Orchestrator chose" from "the caller named". The
boundary was attached to the wrong one.

### "Created" is not "parent" — a correction found in the building

Ruling 4 says a runtime may address *the runtime it reports to and the runtimes it
created*. Implemented as a check on `parent_runtime_id` alone, it broke the subagent
flow outright — and the reason is a distinction this codebase already made deliberately.

`parent_runtime_id` means **the runtime this work reports to**, and it is *re-pointed*
once the reporter is known: a subagent is created through the **tool** runtime's
conduit, then re-parented to the **agent** waiting on it. The handshake is create →
send the task → re-parent → send `proceed`. A boundary checking parentage revokes the
creator's port at the re-parent, so `proceed` is refused and the subagent never runs.
The suite caught it as a timeout, not as a permission error, which is what made it look
like a hang.

So the record now carries **`created_by_runtime_id`** as well: set at creation, never
moved by `reparent`. One field cannot serve both — addressing needs the creator (a
capability it was handed), reporting needs the reporter.

**The boundary is therefore lineage, not parentage**, and symmetric in both relations:
a runtime may address the runtime it reports to, the runtimes that report to it, and
the runtimes it created or that created it.

### The boundary that was not one

`_port_within_session` was a **session** check, and when `D7` removed session as the
scoping concept it was replaced with a *lineage* check — like for like, without asking
whether the check had been earning its place. It had not.

**What it was supposed to stop:** a runtime naming a target it was never given. Walk
that through and it does not survive:

- Ids cannot be guessed — `uuid4().hex[:12]`, and a session's transcript names only its
  own runtimes.
- The only way to hold another session's id is to read it off disk. But anything that
  can read `runtimes/*.json` can read `sessions/*.json` in the same directory — the
  transcript itself. A filter here withholds an *address* from something already
  holding the *data* the address leads to.
- Measured, the worst outcome of a cross-session send was a wasted turn: the package
  has no handler there, the victim's runtime returns to idle. Not the cross-session
  write the original session check prevented, which required `session_input`.

**What it cost was concrete.** Identity is a process-lifetime fact. The shared tool
runtime is recreated with a new id on every start, so after a restart it could no longer
address a job it had created — reported as `invalid`, indistinguishable from "gone". The
same applies to any book-based alternative: `D5` makes open requests transient, so the
requester's controller is empty after a restart too. Every identity-based guard has this
property; only durable ownership does not.

**What remains.** Ownership is checked where it is durable — `require_session_job`,
against the manifest, which survives restarts and is what actually stops a model reaching
another session's job. A runtime still cannot address an **interface**: that is not peer
isolation but the rule that only the Orchestrator writes to the user's screen, and it is
kept. Sender identity is still fixed at hand-out time, so traffic stays attributable
whatever id is named.

The real isolation question this exposed is unrelated to ports: the shell tool has **no
working-directory confinement** — `working_directory` is model-supplied and nothing
checks it against the workspace. Recorded here because it was found here; it deserves its
own decision rather than being folded into the conduit.

### Work this implies

- `SESSION_HOST_RUNTIME_KINDS` loses `standby_tool` and becomes agent-only. `agent` and
  `subagent` are the session-scoped kinds; `standby_tool` and `job` are not.
- `_find_runtime_by_kind` stops deriving a session
  ([orchestrator.py:805](src/aiix/orchestration/orchestrator.py:805)) and resolves
  `standby_tool` to the orchestrator's singleton, minting it if absent.
- `create_runtime_of_kind` stops gating on `source.record.session_id`
  ([orchestrator.py:850](src/aiix/orchestration/orchestrator.py:850)).
- ~~`_port_within_session` becomes a parentage check.~~ **WITHDRAWN — there is no
  filter.** A lineage check was built and then removed; see "The boundary that was not
  one" below. `RuntimeConduit.get_port` now resolves any runtime, refusing only
  *interfaces*, which is a different rule and still stands.
- **BUILT:** per-operation session attribution. `RuntimeObject.start_operation` takes the
  session the *work* belongs to, defaulting to the runtime's own. The scheduler enforces
  `max_active_operations_per_session` off `record.session_id`; a runtime shared across
  sessions has none, so without this every session's operations would share one bucket
  and the per-session cap would silently become a global one, letting a busy session
  starve the rest. Tool execution was already session-agnostic — it reads the session off
  the request — so only admission needed telling.
- `stop_session` can no longer collect a session's non-agent runtimes by session id; it
  walks the ownership tree from the session's agents instead.
- `RuntimeRecord.session_id` stops being required for all kinds — a schema change, so
  the startup reconciliation report and any stored records need a read path that
  tolerates its absence.

### What it cost, and what it broke on the way

Four things were wired to `session_id` that had nothing to do with scoping, and each
failed *silently* rather than loudly — which is the pattern worth remembering here: a
session comparison against `None` does not raise, it simply never matches.

1. **The router refused the tool runtime's own replies.** `_validate_source` compared
   the source's session against the message's; the shared tool runtime has none, so
   every result it returned was rejected as "cross-session routing". The result was
   dropped, the requester stayed in `await_response`, and the suite **hung**. It took a
   `faulthandler` dump to find, because the failure surfaced as no output at all.
   A source with no session is not cross-session — it is session-agnostic.

2. **The router refused messages *to* a job**, for the mirror-image reason. Permission
   now follows the **owning** session — `RuntimeRegistry.owning_session_id` walks to the
   nearest ancestor that has one — rather than a bare field read.

3. **Lifecycle projections stopped.** A subscription watches a session; a job no longer
   carries one, so `signal.runtime.updated` matched nothing and the frontend was told
   nothing. Same `owning_session_id` walk fixes it.

4. **The first update still went missing after that**, because a job was re-parented
   *inside* its own operation — by which time it had already announced `running` while
   still pointing at the sessionless tool runtime. Binding the reporter now happens when
   the spec arrives, before the work starts.

**A dropped response now cancels the request it answers.** `_deliver_runtime_response`
returned a `bool` nobody read, so an undeliverable reply left the requester blocked
forever. An unbounded wait is worse than a bad outcome; it now cancels, and
`await_response` raises.

**Per-operation session attribution earns its keep here.** Jobs are created sessionless,
so the scheduler is told the session of the *work* at `start_operation`.

### Data

No compatibility path, by decision: `SESSION_SCHEMA_VERSION` 8 → 9, and stale
`~/.aiix/sessions` + `runtimes` were removed rather than migrated. `memories/`,
`profiles/` and `config.json` were left alone — they are unrelated to this schema and
not reconstructible.

---

## D5. The session context is the only request book — **DECIDED, BUILT**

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

## D4. Ports are the communication primitive — **DECIDED, BUILT** (source: `communication_system.md`)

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

### Open questions — **ALL RESOLVED**

1. **`port.send` outcomes — RESOLVED.** The draft listed `accepted | unknown_data`.
   Capacity and lifecycle rejection also had to be representable — a full inbox, a
   closed target — or backpressure disappears. Built as
   `accepted | rejected | invalid_target | unknown_data`, admission only, never an
   outcome.
2. **What `name` denotes — RESOLVED.** It is the *topic the receiving runtime
   dispatches on*, not a request/update distinction: initial-vs-update is already
   carried by whether the signature is known. Names in use: `session_input`, `update`,
   `tool_exec`, `shell_job`, `subagent_task`, `proceed`, `event`. A receiver **raises**
   on a name it has no handler for, so a name and its handler land in one change.
3. The source draft ends mid-sentence ("in case runtime module is"), presumably
   "busy" — which matches the runtime-level inbox already built.

### Already built to match

The runtime-level inbox that accepts idle or busy, the wake on `send`, the
signature-keyed book keeper, and the activity recorder all exist. The recorder taps the
event bus today and should move to the port layer, where the draft places it.

---

## D3. Targeted port delivery; developer mode records to JSON — **DECIDED, BUILT**

Messages are delivered to the **port they are addressed to**.

Built in three passes: the output plane deletion gave each frontend its own inbox,
`D3a` gave inbound a single route and the recorder full coverage of it, and `D3b` made a
response go to the port that asked.

Developer mode is an Orchestrator-level activity recorder that writes directly into the
workspace. It does **not** use the queue or the ports, and there is **no toggle
request** — it is controlled by config, and the destination is derived from the
workspace rather than supplied by a caller.

**Consequence: the output plane can be deleted outright — BUILT.** An earlier version of
this decision kept the output bus alive as a developer-mode tap. Recording straight to
disk removed that reason, so nothing needed `emit` / `poll_output` / `drain_output` once
ports carried delivery. They are gone; the bus keeps only its inbound planes, and each
frontend receives on its own `InterfaceInbox` (`src/aiix_interface/inbox.py`).

### Correction to the premise: today was not broadcast

The output plane was a single `queue.Queue` drained by `poll_output` / `drain_output`.
`get()` removes the item, so it was **single-consumer**, not fan-out — every event
landed in one undirected queue that one frontend drained.

The practical consequence: **multiple interfaces could not work at all.** Two frontends
draining the same queue would steal each other's events. Port addressing is what makes
multi-interface possible, not merely tidier — and with one inbox per attached frontend
that is now structurally true rather than aspirational.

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

**The intent is total: turn the mode on and everything the Orchestrator can see is
copied to disk.** That follows from ports — the Orchestrator owns every route, so it can
observe every hop, and the port tap exists precisely because that traffic never touches
the bus and would otherwise be invisible.

### Coverage: what "all activity" actually captures — **1–4 BUILT (D3a); 5 open**

The tap is in the right place. The claim that everything passes it was **not true**, and
the gaps were not obvious from reading the recorder. Items 1–4 are now closed:

1. ~~**Not everything goes through a port.**~~ **FIXED.** Seven `GatewayClient` methods
   wrote straight to the bus rather than through the port the frontend attached with.
   All now use `_send`. `interrupt_run` included: the emergency plane is chosen by
   `event.type.is_emergency` inside `submit`, so the plane an event lands on is a
   property of the event, not of which method enqueued it — routing it through the port
   keeps the preemption and gains a stated sender.

2. ~~**`EventBus.submit` skips the recorder.**~~ **FIXED.** `submit` now observes like
   `put_input` and `put_emergency`, so an inbound event produces an `in` record whichever
   route it took. A port-routed one produces a `port` record as well — the same pairing
   outbound has, where `out` says what was said and `port` says who it was handed to.

3. ~~**Failed sends leave no trace.**~~ **FIXED.** `Port._record` is reached on every
   path, including the two early returns. Refusals name both ends and carry the package,
   like every other port record.

4. ~~**The outcome is never recorded.**~~ **FIXED.** Every port record carries an
   `outcome`. It is written **before** delivery as `sent`, deliberately: delivery can be
   synchronous and a woken worker can emit immediately, so recording afterwards would let
   a reply appear in the log ahead of the message that caused it. A send that then fails
   adds a second record carrying the refusal.

5. ~~**One real second conduit.**~~ **FIXED.** `RuntimeRouter` delivered
   `INSTRUCTION_SEND` by calling `target.queue_instruction` directly, not through a
   port, so that hop was unobserved. Both callers were Orchestrator-side and already
   built a `session_input` package; they now send it through a port, and the router's
   delivery path — the enum member, the payload, the `before_delivery` hook — is gone.
   **The router queries and controls; it no longer delivers.** Its ordering guarantee
   moved to `Port.send(..., on_queued=...)`, which runs the callback once the package is
   in the inbox and before the target is woken. Three other direct `queue_instruction`
   calls
   ([agent_turn.py:330](src/aiix/orchestration/agent_turn.py:330),
   [orchestrator.py:1744](src/aiix/orchestration/orchestrator.py:1744),
   [shell_execution.py:491](src/aiix/runtime/shell_execution.py:491)) are **benign** —
   each re-queues a package into the inbox it came from, already recorded on arrival.
   Recording those again would double-count something that never moved.

Closing 1 and 2 together is what makes the rule statable as one sentence: **one route
in, one tap on it.** With 5 closed as well, **ports are the only conduit that delivers a
package**, which is what makes the developer-mode guarantee statable at all.

Pinned by three tests in `test_activity_recorder.py`, each checked against a reverted
implementation before being trusted: `_test_refused_sends_are_recorded`,
`_test_every_inbound_route_is_recorded`, and `_test_the_frontend_has_one_inbound_route`.
The third was **vacuous on its first writing** — startup requests already went by port,
so "some port record from the frontend exists" passed with or without the change. It now
pins the interactive `request.run.message` by its own `request_id`.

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

### Routing rule — **REVISED by D7; BUILT**

Originally stated as two bullets:

- **Request responses** → the originating port only.
- ~~**Session-scoped events** → every port attached to that session.~~ **WITHDRAWN.**

The second bullet assumed a port can be attached to a session. `D7` settles that it
cannot: **no port is ever attached to a session.** Interfaces are workspace-scoped on
purpose — a frontend outlives any one session — and the code already says so
([orchestrator.py:277](src/aiix/orchestration/orchestrator.py:277)). So the rule reduces
to its first bullet: **a response goes to the port that asked, and nothing else is
targeted.** Events with no originating request stay broadcast to every attached
interface, because there is no narrower set they could belong to.

**How it works.** `RuntimeInstruction` carries a `source`, stamped by `Port` from the
identity it was bound to at hand-out time — never read out of the package, since a sender
that could write its own name there could write someone else's. `InterfaceEndpoint`
passes it to the delivery callback, so `_deliver_to_self` learns who sent each inbound
event and records `request_id → interface_id`. `_publish` then addresses the origin when
it knows one and broadcasts when it does not.

That keeps `D2`'s rule intact: the identity comes from the routing layer, so a frontend
still cannot name itself.

**The map is bounded from both ends.** An entry is dropped when the request closes — the
same signal the requester uses to stop waiting — and again when its interface detaches,
because **a request whose frontend leaves never closes**. Either alone leaks: closing
alone leaves the departed frontend's open requests pinned forever, and detaching alone
leaves every completed request's entry behind. Forgetting happens *after* delivery of the
closing event, or the close itself would broadcast.

**Not done here:** telling a runtime still working on a request that nobody is waiting.
`D1` calls for a synthesized final response; today the work continues and closes into a
dropped reply. Recorded under `D2`'s port-lifecycle section.

### `RenderNotice` should leave the bus entirely — **BUILT**

`RenderNotice` is explicitly *not* part of the contract — it is the frontend talking to
its own renderer. It rode the output queue only so the single consumer kept it ordered
with real events.

Now that each interface has its own port and its own renderer, frontend-local chrome is
purely local and lives beside the inbox in `aiix_interface`. It still shares the inbox
queue, which keeps chrome ordered against real events — the only property the bus was
ever providing it.

### Ordering — **BUILT**

The output queue's single consumer was what preserved stream-chunk order — true by
accident, and only while exactly one frontend existed. Per-port delivery preserves
ordering **per port**, one queue per attached frontend, which makes it structural rather
than inherited. `test_ports` checks the other half by absence: a package addressed to one
interface does not appear in another's inbox.

### The inbox is where the envelope stops

`InterfaceInbox.deliver` unwraps an `event` package into the `Event` every consumer
already reads, so the renderer, `filter_output_item`, the TUI and the test harness were
untouched by the carrier change. A package that is *not* an `event` becomes
`RenderNotice(kind="port")` rather than being dropped: a frontend that cannot parse
something should still be able to show that it arrived.

### The recorder's outbound tap moved off the bus

It lived on `EventBus.emit`, which no longer exists. `Orchestrator._publish` is now the
only place outbound traffic passes, so `_record_outbound` sits there, and it records
*before* delivery — a backend nobody is attached to still records what it would have
said. The bus keeps the inbound tap alone. An outbound event therefore records twice:
`out` for what was said, `port` for the hop that carried it to a particular frontend.

### Existing hook

`develop_mode` already exists as a config key
(`src/aiix_interface/default_config.json`, read in `src/aiix_interface/config.py`, used
by `src/aiix_cli/app.py`), so the flag has a home.

---

## G8. Open requests are transient; the work they track is durable — **BUILT**

### Status: the substance is built; the "one walk" is not, and may not be worth it

Every constraint this finding names is **already respected** — by four cooperating
steps rather than by one pass:

| Constraint | Where it lives |
| --- | --- |
| Three outcomes: revived / *deliver-then-drop* / lost | `ShellExecutionUnit.prepare_startup_recovery` |
| Revivability is per kind | `REVIVABLE_RUNTIME_KINDS`, checked before the manifest walk |
| Hosts before per-request runtimes | `reconcile_startup` **raises** if any runtime exists |
| The list says *what*, not *how* | each kind reads its own durable spec |

What was actually missing was a **test**. The middle outcome — a job that finished while
aiix was not running is neither alive nor lost, and still owes its close report — had no
coverage at all, in a codebase whose own method note says an untested path is unproven.
`_test_job_finished_while_down_is_delivered_not_lost` now pins it, and was checked
against three separate reversions: the finished job falling through to `lost`, the
completion notice not being written, and the record not being synced to `terminated`.
All three are caught.

**What remains is structural**: collapsing the manifest walk, the record walk and the
session walk into one. The stated prerequisite is moving `_drain_tool_inbox` off the
Orchestrator, which reaches tool dispatch — and `D7` just demonstrated what that class
of change costs, with four separate silent breakages and one deadlock that took a thread
dump to find. The gain is that the ordering constraints would be expressed once instead
of in four comments. That is a real readability win and **not** a correctness one.

Recorded as a deliberate stop, not an oversight: **do the unification when something
needs it** — a new revivable kind, or recovery logic that has to branch per kind in more
than one place. Until then the four steps are correct, ordered, and now tested.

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

### Queries follow the request/update workflow — **BUILT**

A job query used to call `ShellExecutionUnit` directly: the tool closed over the object
and read a durable manifest on its own thread, to answer for state a different runtime
owns. That is the one thing ports exist to prevent, and it is why the item below reads
as though nothing needed doing.

It is now an ordinary request. The tool plans a signature, sends `shell_job_query` to
the job's port, and waits; the job answers inline — a query is a read of state it owns,
not work, so it never consumes the one operation slot a job runtime has — and reports
back as an `update` carrying the requester's signature, which the requester applies to
its own book. Exactly the path a job's own start report takes.

**A live job is asked; a departed one is read.** A job runtime is one-shot, so an
unreachable port means the job finished and was retired. Nobody is left to ask, and the
durable record is the only thing still holding the outcome — which the requester was
already told once, as the close report in its transcript. Routing does not remove that
read; it confines it to the case where addressing is impossible.

Three defects surfaced only because the query started routing, having been invisible
while nothing ever addressed a job after creation:

- **Two of three job-creation paths never installed an inbox handler.** A reattached or
  foreground-started job accepted packages and never looked at them, so a sender was
  told `accepted` and waited on an answer that could not come.
- **`await_response` was unbounded.** `accepted` says the package reached an inbox, never
  that an answer is coming. A job dying between the two would have hung the tool call
  forever. Now bounded by `wait_seconds` plus room to reply.
- **The routed path was untested.** Every query in the suite took the fallback, because
  the test helper supplied a conduit but no controller. Fixed, and now pinned by removal:
  with the unrouted read made to raise, a query against a *running* job must still
  succeed.

### "Queries need no side table" — **superseded by the above**

The last open item on this finding read: *`shell_job_status` on a finished job is
redundant — the close report is already in the transcript, and that is the record — so
this removes the durable-manifest read from the query path.*

Traced, and it does not survive contact:

- **A running job's state lives only in the manifest.** Nothing else knows the return
  code, byte counts or tails, so the read cannot leave the query path for the case the
  query exists to serve.
- **The query is the only thing that notices a dead supervisor.**
  `reconcile_live_health` runs from the job module's monitor loop, from `status`, and
  from `wait`. There is **no periodic sweep**. For a job nobody is monitoring — the
  normal state of a detached job between turns — asking is what detects that its
  supervisor stopped, terminates the orphaned process tree, and marks it cancelled.
- **`status`'s write pairs with that.** `_sync_terminal_runtime` at the end of `status`
  is not repair-on-read duplicating recovery; it brings the runtime record in line with
  a manifest the same call may have *just* moved to terminal. Removing it leaves a stale
  record after a query-triggered cancellation.

What the item observed is real but is not an architectural claim: an agent that already
has the close report in its transcript has no reason to ask again. That is a matter of
tool description and prompting, not of the query path.

Nothing to build. Recorded so it is not picked up again on the strength of the original
one-line summary.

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

## G10. Remove `signal` / `info`; one request/response system — **DECIDED, MOSTLY BUILT**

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

### ~~DECIDED: the frontend registers as a runtime~~ — **WITHDRAWN**

Superseded by `D2`: the frontend is a **port**, not a runtime. It gets an ID so it can be
addressed, and nothing more — no `RUNTIME_KINDS` entry, no runtime status, no
`RuntimeObject`, no `RuntimeRecord`. Read `D2` for what having an ID does and does not
imply; this paragraph is kept only so the reversal is visible rather than silent.

### Consumers to adapt

`src/aiix_cli/renderer.py`, `src/aiix_tui/app.py`, `src/aiix_interface/protocol.py`,
and the handshake events (`accepted` / `busy` / `error`) — see G9, which this
decision largely subsumes.

### Status

**Built:** the final/non-final distinction is *carried* rather than inferred — every
outbound event states whether it closes its request, `signal.busy` is folded into the
handshake as `accepted` with `status: "busy"`, and the carrier is gone (the frontend
receives on its own inbox, addressed by port). That is the substance of this finding.

**Left:** renaming `signal.*` / `info.*`. It is cosmetic next to the above — the
semantics already ride on `final` — and it is churn across the CLI, TUI and client. Best
done when a real out-of-process bridge makes those strings a serialised contract rather
than internal labels. **Do not pick this up merely because it is the last unticked box.**

---

## G5. Convert `ShellExecution` and `SubagentService` into runtimes — **DECIDED, BUILT**

`ShellExecution` and `SubagentService` become `RuntimeObject`s rather than services
that construct them. Built: `subagent` and `job` are both `PER_REQUEST_RUNTIME_KINDS`
([models.py:20](src/aiix/domain/models.py:20)), created through the explicit door and
addressed by id. Each reaches everything else through the Orchestrator instead of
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

## G12. Concurrent writes to durable state — **AUDITED; one bug, fixed**

A session record is loaded fresh on every `get_session`, mutated, and saved back
*whole*. Fourteen mutators did that without holding `_message_lock`, so two agents in
one session could read the same version, change different parts, and have the later
write silently discard the earlier one. **Measured before fixing: eight agents writing
concurrently, seven lost every update.** Not a rare interleaving.

This is the multi-agent failure mode, and it is *not* cross-session — sessions are
separate files. It is inside one session, where a parent and its subagents share a
record and run at the same time by design. Fixed by `@_serialised`, holding the existing
`RLock` across the whole load-mutate-save; covering the **load** is the part that
matters, and the test catches a version that does not.

Having found one instance, the other durable objects were checked for the same shape:

**Runtime records — not the same bug, one low-severity residual.** A live runtime
mutates and saves `self.record`, a single shared object, under its own lock; concurrent
writers therefore *converge* rather than clobber. `RuntimeRegistry.reparent` mutates that
same object without taking the runtime's lock, so a save can serialise a half-updated
object — memory stays correct and the next save repairs the file, but a crash in that
window could persist a record missing one field.

Deliberately not fixed: taking the runtime's lock from inside the registry inverts the
documented lock order (runtime lock → orchestrator lock), which has already produced one
deadlock in this refactor. Worth doing carefully, not casually.

**Job manifests — not affected.** `job.json` has exactly one writer per phase. The
supervisor owns it while it lives and is the one that sets `cancelling`; aiix signals
cancellation through a separate `cancel.request` sentinel and only writes the manifest
once the supervisor is gone. The protocol is cross-process and correct, which no
in-process lock could have made it.

---

## G11. `RuntimeObject` start/terminate — **AUDITED; one gap, one trap**

### Start is uniform in mechanism, deliberate in its differences

Every kind goes through `RuntimeRegistry.create`: scheduler admission, durable record,
conduit minted at creation, module wrapped. They differ in four parameters, and each
difference is principled rather than incidental:

| kind | `max_operations` | `persistent` | `admission_timeout` | inbox handler |
| --- | --- | --- | --- | --- |
| `agent` | 1 | True | default | `_wake_runtime` |
| `standby_tool` | 8 | True | default | `_drain_tool_inbox` |
| `job` | 1 | **False** | `None` | `_drain_job_inbox` |
| `subagent` | 1 | **False** | `None` | `_drain_subagent_inbox` |

### Terminate is uniform for persistent kinds and *implicit* for one-shots

A persistent runtime is terminated by someone deciding to: `stop_session`, `stop_all`,
`cancel_runtime`. A one-shot terminates **by finishing** — `_run_operation` transitions
it to `terminated` when its single operation ends, however that went, because success or
failure travels in the request's final response rather than in the status.

### The gap: a one-shot runtime has no lifecycle backstop

Termination depends entirely on an operation *running and ending*. A one-shot that never
starts one never terminates, and **nothing reaps it** — retention prunes only records
already in a terminal state. It holds a scheduler slot against `max_active_runtimes` and
a live record indefinitely.

The only thing standing between that and a leak is discipline at each creation site:
every create-then-send path cancels the runtime by id when `send` does not return
`accepted` (`subagent.py`, and four sites in `shell_execution.py`). That is correct as
far as it goes — but **`accepted` means "queued", not "will run"**. Any defect between
queueing and starting leaks the runtime, and the caller has no way to notice.

Not hypothetical: until this session, two of three job-creation paths never installed an
inbox handler, so a reattached or foreground-started job accepted its work package and
never started it. The runtime would have sat non-terminal forever. The bug was found
because a *query* went unanswered, not because anything noticed the leak.

**DECIDED: no backstop.** Per-site disposal is the only guarantee, and that is accepted.
Whether a request was ever started is not something the system needs to track: the leak
costs one admission slot out of `max_active_runtimes` (256, and 32 per session), and
startup reconciliation marks every non-terminal record `lost`, so nothing survives a
restart. It also requires a defect to occur at all. A timer-based sweep would buy a
bounded, self-clearing cost at the price of a rule this design has otherwise avoided.

Worth knowing rather than acting on: a leak that recurred *per turn* rather than per bug
would reach the 32-per-session limit quickly. That is a symptom you would notice through
admission failures, not something the sweep would have hidden better.

### The trap: `admission_timeout=None` does not mean "no timeout"

It means *use `limits.admission_timeout_seconds`* (`_wait_for_capacity` resolves `None`
to the configured default). Every per-request creation passes `None` and is therefore
**bounded**, which is the opposite of what the name suggests. Worth knowing before
someone "fixes" an apparent unbounded wait, or copies the parameter expecting it to
block forever.

---

## G11 (original finding, kept as history) — **AUDITED above**

**Severity: low.**

Point 1 of the target architecture (start / terminate) has not been checked against
the implementation. Termination machinery clearly exists — `request_cancel`, a
`_closed` flag, `_TERMINAL_STATUSES`, and module `close` delegation
([runtime_object.py:431-465, 594-598](src/aiix/runtime/runtime_object.py:431)) — but
no audit was done of whether start/terminate is uniform across runtime kinds, or
whether one-shot and persistent runtimes differ in ways that matter.

Recorded so the remaining feature of point 1 is not assumed complete.
