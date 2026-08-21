# Runtime and communication refactor — what changed

Branch `dev/0.1.0`. This is the record of what the refactor has actually changed and
why. It is not a plan: **`refactor.md` is the authoritative document** — it holds the
decisions (`G*`/`D*`), what is settled, and what is next. This holds what is now true in
the code, and the reasoning behind each change.

Entries are grouped by the thing they changed, newest work last within each group.

---

## Ports

### The conduit is bound to a runtime, not asked for by one

A runtime never receives `OrchestratorIO`. It receives
`orchestrator.io.for_runtime(id)` — a `RuntimeConduit` fixed to its own identity —
and calls `get_any_port(kind)` with no routing context of its own. The session a
capability resolves within comes from the asking runtime's registry record.

The earlier signature was `get_any_port(kind, session_id)`. Routing context a caller
supplies is routing context a caller can forge.

**Removing the parameter was not enough on its own.** Keyed on `source_runtime_id`
instead, the forgeable field is merely renamed. So the conduit is *held*:

- `RuntimeRegistry` takes a `conduit_factory` and mints each runtime's conduit at
  creation, bound to the id it just assigned.
- `RuntimeObject.conduit` holds it; every `RuntimeOperationContext` carries it.
- A module routes through the context its wrapper built for it, so it has nothing to
  name but the capability it wants.
- `RuntimeToolGateway.execute` takes `conduit=` and holds no routing at all.
  `ToolExecRequest.source_runtime_id` survives as a *label* for correlation and
  session-config lookup, and routes nothing.

A composition built without a `conduit_factory` yields runtimes that can reach no one,
which is what a read-only diagnostic build wants.

### Two doors, and only one of them creates

| Call | Behaviour |
| --- | --- |
| `get_any_port(kind)` | Idle first, else any existing, else create. Asking is free and repeatable; acquiring a port has no side effect. |
| `get_port(runtime_id)` | Never creates. A missing or closed target reports `invalid` — which is what `lost` means to the caller. |
| `create_runtime(kind)` | The explicit door. Returns a `runtime_id` the caller keeps and addresses from then on. |

A kind whose runtime carries exactly one piece of work must use the explicit door:
`get_any_port`'s "else any existing" fallback would hand a second job to a runtime
already running one. **Shell jobs create, then send by id.**

An earlier draft made `get_any_port` mint for per-request kinds. That was wrong — it
turned port acquisition into a side effect, so every speculative ask orphaned a
runtime.

### Naming a target is not filtered

`RuntimeConduit.get_port(target_id)` resolves any runtime. It refuses only an
**interface** — a different rule, and one that stands: only the Orchestrator holds
interface ports, so a runtime cannot write to the user's screen without passing through
the one place that can watch what is said.

There was a session filter, replaced by a lineage filter under `D7`, and both are gone.
Ids cannot be guessed, a session's transcript names only its own runtimes, and anything
able to read another session's ids off disk can read that session's transcript from the
same directory — so the filter withheld an address from something already holding the
data. Meanwhile it broke real reachability: identity is a process-lifetime fact, so a
restarted tool runtime could no longer address a job it had created, reported as
`invalid` and indistinguishable from "gone".

Ownership is enforced where it is durable instead: `require_session_job`, against the
manifest. Sender identity is still fixed at hand-out time, so traffic stays attributable
whatever id is named. See `D7`, "The boundary that was not one".

### Unknown packages raise

The agent, the standby tool runtime, and the job runtime all raise `NotImplementedError`
for a package name they have no handler for. Silently skipping loses work whose sender
was told `accepted`; treating an unknown package as generic text applies it under a
policy nobody chose.

One deliberate asymmetry on update type: **absent** is legitimate — ordinary session
input carries no mark and is always worth a turn — while **present but unrecognised**
raises. Previously both collapsed to `update_type is None` and were treated as
inference-worthy, so a typo'd type string silently bought a model call.

---

## Runtime kinds

Cardinality and revivability are properties of the kind, declared in
`domain/models.py`, not conventions each caller re-remembers.

- `SESSION_HOST_RUNTIME_KINDS` = `{agent}` — one per session.
- `ORCHESTRATOR_RUNTIME_KINDS` = `{standby_tool}` — one per *orchestrator*, shared by
  every session (`D7`).
- `PER_REQUEST_RUNTIME_KINDS` = `{subagent, job}` — a fresh one per piece of work.
- `SESSION_SCOPED_RUNTIME_KINDS` = `{agent, subagent}` — what a session scopes. A
  subagent is an agent; per-request and session-scoped are different axes.
- `REVIVABLE_RUNTIME_KINDS` = `{job}` — kinds a restart may reattach to.

**Why only jobs are revivable.** A job's work lives in an external OS process: the
supervisor is spawned detached and survives the aiix process, so reattaching only
resumes a watch on something still happening. A subagent's work was in-process
inference; nothing survived to reattach to, so "reviving" one would re-run the model
and repeat every tool effect the original already committed. A subagent that did not
finish is lost, and lost is the honest answer.

The Orchestrator holds a factory per per-request kind (`register_runtime_factory`).
This is where G6's "the Orchestrator creates a runtime because none can receive the
request" stops being a description and becomes the mechanism.

---

## A session scopes agent runtimes only

`D7`. A session scopes `agent` and `subagent` and nothing else. `standby_tool` is one
per **orchestrator**, shared by every session; `job` is scoped by neither and belongs to
the agent it reports to. `RuntimeRecord.session_id` is now `str | None`, and
`SessionRecord.tool_runtime_id` is gone (`SESSION_SCHEMA_VERSION` 8 → 9, no migration).

**The addressing boundary is gone, not replaced.** `_port_within_session` briefly became
a lineage check and was then removed entirely — see "Naming a target is not filtered"
above and `D7`'s "The boundary that was not one". Ownership is enforced where it is
durable, against the manifest.

**"Created" is not "parent" — kept anyway.** While the lineage check existed it broke
subagents outright, because `parent_runtime_id` means *the runtime this work reports to*
and is re-pointed once the reporter is known: a subagent is created through the tool
runtime's conduit, re-parented to the agent, and only then told to `proceed`, so the
check revoked the creator's port mid-handshake and the subagent silently never ran.
`created_by_runtime_id` no longer gates anything, but it stays on the record: it is
genuine provenance, and it is what made that handshake explicable.

**Session binding is write-once.** `reparent` could previously overwrite a non-empty
`session_id`, not merely fill an empty one. Nothing did — but a runtime able to change
session would make every "whose work is this" answer a moving target, so rebinding now
raises.

**Whose work is this?** `RuntimeRegistry.owning_session_id` walks to the nearest
ancestor that has a session. Two places needed it and both had been reading the bare
field: the router's permission check, and lifecycle projection.

**Teardown reaches rather than filters.** `stop_session` walks `list_session_tree`:
what the session scopes, plus everything those runtimes own, transitively. Filtering by
session id would leave a session's detached jobs running with nobody to report to.

**Attribution moved from the runtime to the operation.** The scheduler enforces
`max_active_operations_per_session` off `record.session_id`. A shared runtime has none,
so `start_operation` now takes the session the *work* belongs to. Without it every
session's operations would share one bucket and the per-session cap would silently
become a global one.

### The failure mode this whole change has

Every breakage was silent. A session comparison against `None` does not raise — it just
stops matching, and the system carries on doing slightly less than it should. The one
that hurt was the router refusing the tool runtime's own replies as "cross-session": the
result was dropped, the requester stayed blocked in `await_response`, and the suite
**hung**. Finding it took a `faulthandler` dump, because the symptom was no output at
all. A source with no session is not cross-session — it is session-agnostic.

A related miss: a job announced `running` while still parented to the sessionless tool
runtime, because re-parenting happened *inside* its own operation. The reporter is now
bound when the spec arrives, before the work starts.

`_deliver_runtime_response` returned a `bool` nobody read. It now **cancels the request
it could not answer**, so the waiter raises instead of waiting forever. An unbounded
wait is worse than a bad outcome.

---

## Requests

### Dependencies unblock on close, not on success

Two status sets now exist:

- `CLOSED_REQUEST_STATUSES` = `{succeeded, failed}` — reached by a close report. What
  `ready()` and `mark_dispatched()` gate on.
- `TERMINAL_REQUEST_STATUSES` adds `cancelled` — terminal, but **not** a close.

So a **failed** dependency releases its dependents; they read the failure from its
response and decide. A **cancelled** one still cascades, because no report ever
described the work. `respond(final=True, success=False)` no longer cancels dependents,
and `_cancel_dependents_locked` is reachable only from `cancel()`.

This landed before its first consumer: the only live `depends_on` user is the agent's
parallel tool loop, which plans independent groups.

### The `stage=UPDATE` producer exists

A detached job reports its own start through its own conduit as `RequestStage.UPDATE`
carrying `AgentUpdateType.STATUS_UPDATE`. The request stays open — the work has not
finished, it has begun — and the agent records where it stands without spending a
model call.

---

## A job query is a request, not a reach

`shell_job_status` and its siblings used to call `ShellExecutionUnit` directly — the tool
closed over the object and read a durable manifest on its own thread, answering for state
a different runtime owns.

Now the tool plans a signature, sends `shell_job_query` to the job's port, and waits. The
job answers **inline**: a query is a read of state it already owns, not work, so it never
consumes the one operation slot a job runtime has — otherwise asking a running job how it
is going could not be answered until it had finished. The answer travels back as an
`update` carrying the requester's signature, which the requester applies to its own book.
The same path a job's start report takes.

**A live job is asked; a departed one is read.** A job runtime is one-shot, so an
unreachable port means it finished and was retired. Nobody is left to ask, and the durable
record is the only thing still holding the outcome — which the requester was already told
once, as its close report. Routing does not remove that read; it confines it to the case
where addressing is impossible.

### Three things this exposed

All three were invisible while nothing ever addressed a job after creation:

- **Two of three job-creation paths never installed an inbox handler.** A reattached or
  foreground-started job accepted packages and never looked at them, so a sender was told
  `accepted` and waited on an answer that could not come.
- **`await_response` was unbounded.** `accepted` says a package reached an inbox, never
  that an answer is coming; a job dying between the two would have hung the tool call
  forever. Now bounded by `wait_seconds` plus room to reply.
- **The routed path was untested.** Every query in the suite took the fallback, because
  the test helper supplied a conduit but no controller — so the first green run after the
  change proved nothing at all. Now pinned by removal: with the unrouted read made to
  raise, a query against a *running* job must still succeed.


---

## Shell jobs

### `ShellJobStore` — durable state is storage, not a service

Extracted from `ShellExecutionUnit`: manifests, job-directory layout, the transitions
(`mark_lost`, `mark_cancelled`, `sync_terminal_runtime`), completion notices, the
output tail, atomic JSON, and `supervisor_is_healthy`.

It exists separately because durable job state must outlive any single runtime. A
detached job's supervisor survives the process that started it; on the next start
there is no runtime yet, and the only record of what was running is here. The runtime
list says *what* to revive; this says *how*.

### Work arrives as a package

`shell_command` stays one tool, routed on `mode`:

- **foreground** executes in the standby tool runtime that called the tool, and the
  caller blocks on the result.
- **`job`** does `create_runtime("job")` → `get_port(job_id)` →
  `send(shell_job package)`, and cancels the created runtime **by id** on any failure
  after creation.

There is **no fallback**. `mode: "job"` without a conduit is an error, not a reason to
construct the runtime directly — that construction is exactly what G5/G6 removed. A
job runtime is created before its work is known; the spec arrives in the package
(`prepare_job_from_spec` writes the manifest, `_drain_job_inbox` starts the one
operation it exists to run).

### `parent_runtime_id` means "the runtime this work reports to"

Not "whoever called the constructor". Creation goes through the *tool* runtime's
conduit, but the requester waiting on the signature is the agent, so
`prepare_job_from_spec` re-parents the record to it.

This is not cosmetic. Startup reconciliation writes a lost-work notice into the
**parent's** transcript (`_close_orphaned_background_work`). Parented to the tool
runtime, that notice lands where nothing reads it while the agent waits on a request
that can never close.

---

## The frontend is a port

`InterfaceEndpoint` satisfies the one method `Port` calls (`queue_instruction`), so
`Port` needs no idea interfaces exist. It has no inbox and nothing to wake — a frontend
is always listening, so delivery *is* acceptance.

**The handshake is a direct call, not a request.** `attach_interface(deliver)` takes
the frontend's receive channel and returns the `interface_id` it will be addressed by.
It cannot be a request, because creating a conduit cannot travel over the conduit it
creates: a frontend has to be able to *receive* before it can be told anything, and
`request.interface.attach` could only have been answered onto a shared plane. This is
the mirror of `ORCHESTRATOR_TARGET` being a fixed string — both ends of the first
exchange need a name the other already holds. `request.interface.attach` and its
`InterfaceAttach` payload are gone from `EventType`.

`info.interface.attached` **stays**, and is sent through the new port immediately
after registration. It is an announcement rather than a reply, and delivering it is
what proves the port works before startup depends on it — `GatewayClient.attach()`
reads it and checks the announced id against the assigned one. The frontend still
names nothing: an identity it chose would be one it could forge.

**Outbound traffic takes the port route.** `Orchestrator._publish` sends every outbound
event to each attached interface as an `event` package; `_reply`, the activity echo in
`handle`, `_on_runtime_updated`, and `GatewayEventSink` (via a `publish` callable) all
go through it. `_publish_to` is the addressed form, for the handshake announcement that
exists to reach one port rather than whoever is attached.

**A runtime cannot address the frontend.** `_port_within_session` requires both ends to
be runtimes with records. Only the Orchestrator holds interface ports: it observes
runtime traffic and broadcasts it. Leaving this open would let any runtime write to the
user's screen without passing through the one place that can watch what is said.

**Frontends attach at startup.** `GatewayClient.attach()` hands over `inbox.deliver`
and keeps the returned id (`client.interface_id`); the CLI, the TUI and the test
harness all call it before `init_workspace`, so replies to the workspace request
already arrive on the frontend's own port. It needs a `core_tool_service` to attach to
and raises without one — which is how a composition that would have silently fallen
back to the plane now says so.

**Inbound is addressed too — but only partly.** `ORCHESTRATOR_TARGET` (`"orchestrator"`)
is a stable address — stable rather than assigned, because a frontend has to name the
orchestrator before it has been told anything, which is the opposite of an interface id.
On attaching, `GatewayClient` takes a port back to it and sends through `_send`, so that
traffic is addressed and carries a stated sender.

**It sends every request that way** — as of `D3a`. It briefly did not: seven methods
wrote straight to the bus (`send_message`, `confirm_tool`, `stop_session`, `set_secret`,
`select_model`, `resume_session`, `interrupt_run`), carrying no sender and bypassing the
tap develop mode records through. The split fell in the worst possible place, since the
*interactive* path was the one bypassing the port while startup used it.

`interrupt_run` was the one that looked risky and was not. It used `put_emergency`
directly, and the worry is obvious: route a stop through a port and it might queue behind
the input it is supposed to preempt. It does not. `EventBus.submit` routes on
`event.type.is_emergency`, so the plane an event lands on is a property of the **event**,
not of which method enqueued it — and `_deliver_to_self` calls `submit`. The interrupt
tests pin it.

`_deliver_to_self` unwraps an `event` package and submits it. It is still the
transitional shape in the *inbound* direction — addressing has moved to ports, the
input plane still carries the bytes — and it is the one place that changes when the
Orchestrator gets an inbox of its own. Outbound no longer has a counterpart: there is
nothing to unwrap into, because the frontend's inbox is the destination.

**Attaching is now required.** With no port there is nobody to address and `_publish`
drops the event. That is not a lost message: every outbound event answers a request
only an attached frontend could have sent.

**`NotImplementedError` propagates through `Port.send`.** It subclasses `RuntimeError`,
so it was being caught and reported as `invalid_target` — a lie: the target exists and
was reached, it simply has no handler. That is a gap in the code, not an admission
outcome, so it now reaches whoever wrote the send.

---

## The confirmation broker is gone

`ToolConfirmationBroker` owned pending interactions and woke paused agent workers by
signature — a bespoke channel alongside the request machinery that already does exactly
that. It is deleted (`D2`).

The agent plans `confirm_<signature>` on **its own** `RuntimeRequestController` and parks
in `await_response`; `_handle_tool_confirm` answers it like any other request. The
pending entry therefore lives with the requester (`D1`), and the durable interaction
record is the index of what awaits a decision — no side table. `TOOL_CALL_REQUESTED`,
already addressed to the frontend that asked, *is* the ask.

A distinct signature is required: the tool call's own signature is already an open
request for the *execution*, and the two close at different moments — the decision
first, the result after.

**Cancelling a runtime does not cascade into its open requests.** That was assumed and is
not true. Without an explicit hook on the cancellation token, interrupting a run leaves
the worker parked on a decision that will never come. It surfaced as a hang and took a
thread dump to place — the same shape as the router bug in `D7`, and the reason the
confirmation test now carries a `faulthandler` watchdog.

**Stale detection narrowed, deliberately.** The broker kept 2048 resolved signatures; the
durable record retains one. Answering the prompt you just answered still reports `stale`;
an older replay now reports `unknown`. Both are refusals that reach no runtime.

### Tests that hang are barely tests

Four ways to break this were each tried against the implementation. Two were *detected*
only as a 120-second hang, because a broken confirmation parks a worker thread and a
failed assertion never reaches teardown — and one of those cannot be rescued by teardown
at all, since teardown walks the very index the mutation removes.

`faulthandler.dump_traceback_later(60, exit=True)` at the top of the test turns any stall
into a fast failure that prints the blocked frame. All four now fail cleanly instead of
wedging. The watchdog *is* the thread dump, taken automatically.

---

## Subagents

Two things tied a subagent to its parent's in-process objects. Both are gone, which is
what the port model required — neither could travel in a package.

**The sink is its own.** `SubagentService.set_event_sink_factory` binds how a subagent
builds the sink it reports through; the Orchestrator supplies one that publishes to
attached interfaces, correlated to the request that asked for the subagent. Previously
the parent's *live* `event_sink` object was passed into `start()`, which made the
parent's object part of the subagent's interface. Equivalent to a reader, and no longer
a coupling.

**The start gate is a package.** A subagent must not report completion before the
parent's transcript records that it started — a result whose cause is not in the
transcript is a result nobody can account for. That ordering used to be a `release`
callable handed back on `SubagentStart` and invoked as `after_append`. The parent now
sends a `proceed` package addressed to the subagent's `runtime_id`; the runtime's inbox
handler releases the gate. The `threading.Event` survives as how the arrival reaches the
waiting thread, which is a detail *inside* one runtime rather than an interface between
two.

**Creation goes through the Orchestrator.** `create_subagent_runtime` is registered as
the `subagent` factory; `start()` does `create_runtime("subagent")` →
`get_port(id)` → `send(subagent_task package)`, the same two steps shell jobs take. The
runtime is created before its task is known, which works because the engine is
task-independent — the profile, config and prompt all arrive in the package.

**Failures after creation are asynchronous.** `send` returns admission, never an
outcome, so there is no return value left to put an error in. An unknown profile,
agent-creation failure or refused admission is reported the way any background failure
is: as a completion carrying the error, correlated to the parent's tool signature. Only
the *request* is validated synchronously — an unknown `subagent_type` is a bad ask and
is answered immediately. Delegation still refuses outright without a conduit, rather
than starting a subagent that can never be released.

**`parent_runtime_id` is re-parented to the requester**, as for shell jobs: creation
goes through the tool runtime's conduit, but the agent is who waits. `RuntimeRegistry.
reparent` now holds that rule in one place instead of two open-coded copies reaching
into the repository.

**Verified by removal, not by a green suite.** With no `proceed` sent, the subagent sits
at zero agent turns; sending one releases it. Counting *messages* would have proved
nothing — the system prompt is seeded at agent creation and is present whether or not
the subagent ever ran.

## Turn execution belongs to the context

`_execute_agent_turn` was a method on the Orchestrator, so creating *any* agent runtime
required the Orchestrator object — an `AgentRuntimeModule` is constructed with the turn
executor. That is why startup recovery could not rehydrate session hosts: it runs at the
`build_application` layer, where no Orchestrator exists.

Nothing in it actually needed the Orchestrator. It needed session services, a way to
publish outbound events, a confirmation broker, and a way to name the session's agent.
`AgentTurnExecutor` (`orchestration/agent_turn.py`) states those as constructor
arguments, and `build_application` builds one when given an `event_publisher`. The
Orchestrator now reads `context.agent_turn_executor` rather than passing a bound method.

Supporting moves:

- `turn_helpers.py` holds `_main_agent`, `_should_run_initial_triage` and
  `_session_updated_payload`. Both the Orchestrator and the executor need them and
  neither owns them; leaving them on the Orchestrator would have made the executor
  import it while it imports the executor.
- `GatewayEventSink` accepts `bus=None` when given a publisher, because with an
  outbound route it has no use for the bus. It rejects being given neither.
- **The confirmation broker moved to the context, and there is exactly one.** Building a
  second (one in the context, one on the Orchestrator) silently breaks confirmation: the
  turn's sink waits on one while the frontend's reply resolves the other, and the tool
  call hangs forever.

A context built without an `event_publisher` has no executor and refuses to run turns
with a stated reason. That is what a read-only diagnostic build is — it can read state
but cannot run a turn.

---


## Startup recovery

### The middle outcome now has a test

Recovery has three outcomes, not two: revived / **deliver-then-drop** / lost. The middle
one is the easy one to miss — a job whose supervisor exited while aiix was down is not
alive, so it cannot be revived, but it is not lost either. It ran, it produced a result,
and the agent waiting on it is owed that result. Calling it `lost` errs in the direction
that costs most: the requester is told nothing can be known about work that succeeded.

`prepare_startup_recovery` has handled this all along. Nothing tested it.
`_test_job_finished_while_down_is_delivered_not_lost` simulates the crash by writing
`result.json` the way a supervisor does, rather than racing a real process to finish
inside the window where aiix happens to be down — same branch, no flakiness — and
asserts the record reads `terminated` rather than `lost`, and that a pending completion
notice names the requesting agent.

Checked against three reversions before being trusted: the finished job falling through
to `lost`, the notice not being written, and the record not being synced. All caught.



**Only the Orchestrator recovers, and it does so in one place.** `build_application` no
longer recovers at all, and the `recover_runtimes` flag is gone. Recovery happens once
at workspace init, immediately before host rehydration:

```
recover_startup_runtimes(...)   # reconcile, reattach, report losses
self._rehydrate_session_hosts() # then the hosts
```

The order is forced from both sides. `reconcile_startup` refuses to run once any
runtime exists, so it must precede the hosts; reattached jobs report to parents that
have to exist, so the hosts must precede any traffic.

**This retires a documented trap rather than working around it.** A read-only build
over a live workspace used to mark the *running* application's runtimes lost, and the
fix was to remember `recover_runtimes=False`. There is now no flag to forget: building
an application cannot recover, because recovery belongs to the only composition that
owns runtimes. `test_runtime_recovery.py` asserts a freshly built application
reconciles nothing.

**Still not a single walk.** The passes are unified in *place* and *order*, not yet in
form: `prepare_startup_recovery` walks job manifests, `reconcile_startup` walks runtime
records, and `_rehydrate_session_hosts` walks sessions. Collapsing them into one walk
over the durable record list needs the inbox handlers (`_wake_runtime`,
`_drain_tool_inbox`) to stop being Orchestrator methods — `_drain_tool_inbox` reaches
tool dispatch, which is a larger move than this one.

---


## Outbound events say whether they close a request

The first half of `G10`. Every outbound `Event` carries `final`: progress leaves the
request open, a result closes it. `None` on inbound events, which close nothing.

`EventType.closes_request` is the default answer, declared once in the contract rather
than at each emit site. Most types are unambiguous — a result closes, progress does
not, and `signal.accepted` is deliberately *not* final because it is the handshake that
opens a request rather than an answer to it. Two cases state it explicitly instead:
`RUNTIME_CONTROL` reports both `queued` (open) and the cancel answer (closed) for
different requests, and `AGENT_INSTRUCTION`'s `applied`/`rejected` both end one.

**What this buys.** `GatewayClient` had `_CHAT_TERMINALS = {RUN_RESPONSE, BUSY, ERROR}`
— a hand-maintained list of which types happen to be terminal. It now asks
`event.final`. Such a list is wrong the moment a type is added, and silently so: the
request never clears and the frontend waits forever on work that finished.

### `signal.busy` is gone

Refusal is a `signal.accepted` carrying `status: "busy"` — and `active_signature` when
a run is in progress — marked `final`, because nothing follows it. `EventType.BUSY` and
the `Busy` payload no longer exist.

A refusal is one of the answers the handshake can give, not a different kind of event.
Modelling it as its own type meant every consumer had to learn two shapes for one
thing: the CLI renderer, the TUI and `GatewayClient` each carried a `BUSY` branch or
listed it in a terminal set. Section 7.2.1 of `docs/event-communication-contract.md` is
marked removed rather than deleted, since the wire history is still worth reading.

Note this is the second place where the *type* cannot decide finality and the emitter
states it — `accepted` normally opens a request, but a busy `accepted` closes one.

### What is left

Renaming `signal.*` / `info.*` is *not* done and is mostly cosmetic next to the above.
The substance of `G10` is the final/non-final distinction being carried rather than
inferred, and that part is now true. The naming is best done when a real out-of-process
bridge makes those strings a serialised contract rather than internal labels.

---


## One route in, one tap on it

Inbound had two routes and the recorder had one tap, in the wrong place. Both are fixed
(`D3a`, under `D3` in `refactor.md`).

**Every frontend request leaves through `_send`.** There is no second inbound route.
A request that goes straight to the bus carries no sender and is invisible to the port
tap, which is what developer mode records through. The one remaining direct path is
`_send`'s own fallback for a client with no orchestrator to attach to.

**`EventBus.submit` is observed.** It was not, and `put_input` was — so a record's
direction depended on which client method a caller happened to use rather than on what
the traffic was. Every inbound event now produces an `in` record whichever route it took,
and a port-routed one produces a `port` record as well. That mirrors outbound, where
`out` says what was said and `port` says who it was handed to. The doubling is
deliberate and symmetric, not an accident.

**Refused sends are recorded.** `Port.send` observed *after* the malformed check and
after resolving the target, so `unknown_data` and `invalid_target` returned before
anything watched them: a message to a runtime that is gone — the line a trace most wants
— was the only line that never appeared. `Port._record` is now reached on every path.

**Records carry an outcome, written before delivery.** `sent` goes down first, then a
second record if the send failed. Recording once, afterwards, would have been tidier and
wrong: delivery can be synchronous, and a woken worker can emit its own traffic
immediately, so an after-the-fact record can land *behind* the reply it caused. A debug
log that shows effects before causes is worse than one with an extra line.

**The router no longer delivers.** `RuntimeRouter` handled `INSTRUCTION_SEND` by
calling `target.queue_instruction` directly, bypassing the port tap — so "ports are the
only conduit" was not true while it existed, and a package sent that way was invisible.
Both callers were Orchestrator-side and already built a `session_input` package; they
now send it through a port, and the enum member, the `RuntimeInstructionSend` payload
and the `before_delivery` hook are gone. **The router queries and controls.**

Its one guarantee moved rather than being dropped: `Port.send(..., on_queued=...)` runs
the callback once the package is in the inbox and *before* the target is woken. The
return value cannot serve — waking happens before `send` returns, so by then the
receiver may already have acted — and that ordering is what lets a request's handshake
be emitted ahead of any reply to it.

Three remaining direct `queue_instruction` calls are benign: each re-queues a package
into the inbox it came from, already recorded on arrival, and recording them again would
double-count something that never moved.

**A bug the migration surfaced.** `Port.send` catches `RuntimeError` and reports
`invalid_target`. `on_queued` is the *caller's* code, so a `RuntimeError` from it was
being reported as an unreachable target — the same lie `NotImplementedError` used to
tell, and about a target that had just accepted the package. `send` now remembers the
failure came from the callback and re-raises instead.

## A response goes to the port that asked

`_publish` addressed every attached interface. With one frontend that is
indistinguishable from targeting, which is why it survived the whole inbox migration
unnoticed.

**The sender is stamped, not stated.** `RuntimeInstruction` carries a `source` that
`Port` fills in from the identity it was bound to at hand-out time. It is never read out
of the package: a sender that could write its own name there could write someone else's.
`InterfaceEndpoint` passes it to the delivery callback, so `_deliver_to_self` learns who
sent each inbound event and records `request_id → interface_id`. `_publish` addresses
that origin when it knows one, and broadcasts when it does not — a lifecycle projection
or a runtime's own request has no narrower set it could belong to. There is no third
case: `D7` settles that a port is never attached to a session.

**The map is bounded from both ends, and needs to be.** An entry is dropped when the
request closes — the same signal the requester uses to stop waiting — and again when its
interface detaches, because **a request whose frontend leaves never closes**. Either
alone leaks: closing alone pins a departed frontend's open requests forever; detaching
alone leaves every completed request behind. Forgetting happens *after* the closing event
is delivered, or the close itself would broadcast.

Detaching does **not** yet tell a runtime still working on that request that nobody is
waiting. `D1` calls for a synthesized final response; for now the work finishes and
closes into a reply that is dropped.

### Verified by reverting

Every behaviour above is pinned by a test that was run against a deliberately reverted
implementation before being trusted — three in `test_activity_recorder.py`, three in
`test_ports.py`. That was not ceremony. **Two of the six passed against broken code on
their first writing**, and both for the same reason: they asserted something that was
already true for an unrelated reason.

- "A port record names the frontend as sender" held because *startup* already went by
  port, whether or not the interactive path had moved. It now pins the
  `request.run.message` by its own `request_id`.
- "After detaching, no origin points at that interface" held because the probe request
  had already closed, so the map was empty either way. It now registers an origin that
  is still **open** — which a completed request cannot provide — and detaches with it
  outstanding.

The pattern in both: an assertion true by coincidence rather than by the change. A test
that cannot fail is worse than no test, because it is counted.


## The output plane is gone

`EventBus` carries inbound traffic only: the input and emergency planes. There is no
outbound queue, no `emit`, no `poll_output`, and no `RenderNotice` on the bus. Every
reply is addressed to an interface port and lands in that frontend's own
`InterfaceInbox` (`src/aiix_interface/inbox.py`).

**Why a queue per frontend rather than one shared one.** Ordering was previously a
property of there being a single consumer — true by accident, and only while exactly
one frontend existed. `D3` requires ordering to hold *per port*. One queue per attached
frontend makes that structural: two frontends cannot interleave into each other's
stream, and a package addressed to one does not appear in the other. `test_ports`
checks the second half by absence, because that is the half a shared plane could not
have had.

**The inbox is where the envelope stops.** `deliver` unwraps an `event` package into
the `Event` every consumer already reads, so the renderer, `filter_output_item`, the
TUI and the harness were untouched by this. A package that is *not* an `event` becomes
`RenderNotice(kind="port")` rather than being dropped — a frontend that cannot parse
something should still be able to show that it arrived.

**`RenderNotice` left the bus entirely** (`D3`), and now lives beside the inbox in
`aiix_interface`. It never crossed the orchestration boundary; it is the frontend
talking to its own renderer. It still shares the inbox queue, so chrome stays ordered
against real events — which was the only reason it was ever on the bus.

**The recorder's outbound tap moved to `Orchestrator._record_outbound`.** It was on
`EventBus.emit`, which no longer exists. `_publish` is now the only place outbound
traffic passes, so the tap belongs there — and it records *before* delivery, so a
backend nobody is attached to still records what it would have said. The bus keeps the
inbound tap alone. An outbound event therefore records twice: `out` for what was said,
`port` for the hop that carried it to a particular frontend.

**`GatewayEventSink` lost its `bus` argument.** Every construction site already passed
`publish`, and with no plane to fall back to a sink without a publisher could not
deliver anything. It raises instead, which beats discovering it as silence.

**What this surfaced.** `test_cli_prompt` built a `GatewayClient` with no
`core_tool_service` and had been running on the plane fallback the whole time. Nothing
failed, because the fallback existed. Removing it is what made the omission visible —
the same shape as the read-only-build recovery bug: a fallback that works is a fallback
that hides.

### Still on the plane's old ground

Two items named in `G10` step 6 were **not** part of this and remain open:

- `ToolConfirmationBroker` still exists. Dissolving it into a deferred-response request
  (`D2`) never depended on the carrier — the outbound ask now travels by port like
  everything else — so it is its own change, not a leftover of this one.
- `_deliver_to_self` still submits onto the input plane. That is the *inbound*
  direction and belongs with giving the Orchestrator an inbox of its own, which is the
  prerequisite for the single startup-recovery walk.


## Developer mode

`core.develop_mode` in the workspace `config.json` is the **orchestrator's own** switch:
it records runtime-to-runtime traffic regardless of whether any frontend asked, which
is what lets recording be turned on for a backend nobody is attached to.
`cli.develop_mode` is the frontend's protocol trace and is honoured as a fallback.

Records land in `<workspace>/dev_act_records/` — `~/.aiix` by default. Three
directions: `in` / `out` (bus traffic) and `port` (runtime-to-runtime, which never
touches the bus and would otherwise be invisible).

A port record carries **both ends and the whole package** — `from`, `to`, `name`, and a
JSON-safe view of `data`. It previously recorded the topic alone, which said an
exchange happened but not what it was. `_describe` degrades anything unserialisable (a
`tool_exec` carries a whole `Event`) to a self-description or its repr rather than
failing: an observer must never damage the traffic it watches.

---

## Bugs found and fixed along the way

### `read_json` did not retry a denied read on Windows

`test_interface_input` was on the "known flaky under load" list. It is not flaky: it
failed roughly **one run in five standalone, on an idle machine**, which is a race.

`write_json` writes to a sibling temporary and `os.replace`s it into place, and it
already retries `PermissionError` twenty times — evidence someone had hit this from the
writer's side. `read_json` had no such guard. On Windows a file cannot be opened while
`os.replace` is swapping it, so a reader arriving mid-swap is denied — not because
anything is wrong, but because a write is momentarily in progress. It now retries on the
same bound, and treats a `FileNotFoundError` after `exists()` as absence rather than an
error, since a concurrent replace makes that window observable too.

Found while checking whether a suite failure belonged to the change in hand. It did not,
and chasing it anyway is what the "be suspicious of the flaky list" note is for: twelve
consecutive clean runs afterwards, where five would previously have produced a failure.

### `os.kill(pid, 0)` is not a probe on Windows

`signal.CTRL_C_EVENT == 0`, so CPython routes that call to
`GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid)` — a real Ctrl+C, not an existence test.
`_process_exists` used it on detached job supervisors during startup recovery, i.e. on
exactly the processes it was trying to keep alive. Supervisors spawn with
`CREATE_NEW_PROCESS_GROUP`, making their PID a valid group id, so the event does reach
them; nothing died only because Windows disables Ctrl+C for groups created that way.
Against a target sharing our console it comes back instead and raises
`KeyboardInterrupt` inside aiix — which is how it was caught.

Now `shell_job_store.process_exists`, using `OpenProcess` +
`WaitForSingleObject(handle, 0)`. **Every test passed before and after**: the suite
never covered it, because the masking is environmental.

### `warrants_inference` was ignored at the yield checkpoint

`AgentUpdateType.STATUS_UPDATE` declares `warrants_inference=False`, and a drain-only
turn always respected that. The *yield* checkpoint did not: on `yield_after_append` it
asked `if not apply_pending_instructions()` — "did anything arrive" — and kept looping
when something had, spending an inference on an update explicitly marked as not
warranting one, purely because of when it landed.

Fixed by deciding on the same basis a drain-only turn uses: keep going only if
something arrived **and** `inference_worthy`. `gateway.calls == 2` in
`test_async_runtime_inputs.py` pins the property.

Found by building the `stage=UPDATE` producer — the first non-inference-worthy
producer the system ever had.

### An unused runtime is not inert

Creating a runtime and sending it nothing leaves it parented to the runtime that asked.
When it is eventually reconciled it reports its own loss to that parent, which lands as
a message and wakes the agent. Creating a runtime commits you to disposing of it,
whether or not any work was sent — which is exactly the failure mode the explicit
creation door makes tractable, since you always hold the id.

---

### A deletion script that removes "until the next `def`" will over-run

Twice now. The boundary regex stops at the next top-level definition, so removing the
*last* function in a group silently swallows everything after it — nine module-level
helpers the first time, five the second. Both times the file still imported and compiled
cleanly, because the names are only resolved at call time.

The second one surfaced as `name '_active_signature' is not defined` inside an error
event, three tests failing and a fourth hanging. Recovery both times: pull the removed
blocks back out of `git show HEAD:<file>` (or the diff) rather than retyping them —
retyping is how `_JOB_ID` and a notification guard got silently altered earlier.

Prefer deleting a *named span* (first line to last line, both stated) over "until the
next boundary".

## Testing notes

Run the suite from PowerShell, not Git Bash — under Git Bash, `/usr/bin/timeout` (GNU
coreutils) shadows Windows `timeout.exe` on the PATH `cmd.exe` inherits, and
`test_shell_jobs.py` fails deterministically on an assertion about `timeout.exe`'s
stderr. That is the shell, not the code.

`test_shell_jobs.py` builds a real orchestrator (`_build_over`) rather than calling
`build_application`, because only the orchestrator mints conduits. Tests adapt to the
design, not the reverse. Consequences worth knowing:

- **The orchestrator owns the result sink**, so a recovered completion is already
  delivered by the time a test looks. Assert that it happened, then *re-arm* the
  durable notice to inspect the submission.
- **Delivery is asynchronous** — the job monitor dispatches on its own thread. Any
  assertion that a notice is still `pending` is a race against the sink.
- **`create_session` does not create runtimes.** Workspace init rehydrates hosts for
  sessions that already exist, so one created afterwards has none — and with no tool
  runtime there is no conduit.

### "Passes when the machine is quiet" is not flakiness

Three separate intermittent failures this refactor turned out to be genuine ordering
bugs in test assumptions, not noise:

1. `test_runtime_frontend.py` compared the *whole* reply list against a two-event
   prefix, so it failed whenever the runtime drained fast enough to append its
   `applied` reply first.
2. `test_ports.py` counted *total* messages to prove an update caused no inference — a
   total moves whenever anything unrelated appends. It now counts agent turns.
3. The same test measured its baseline while an earlier turn was still in flight, so
   that turn's reply looked exactly like the inference under test. It now waits for
   the runtime to go idle first.

A race is the bug. Measure it before calling it flaky.
