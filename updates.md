# Runtime and communication refactor — what changed

Branch `dev/0.1.0`. This is the record of what the refactor has actually changed and
why. It is not a plan and not a handoff: `refactor.md` holds the decisions (`G*`/`D*`),
`NEXT_SESSION.md` holds what to do next, and this holds what is now true.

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

### Naming a target is session-scoped

`RuntimeConduit.get_port(target_id)` resolves only within the asking runtime's session.
Naming a target by id is the one place a runtime supplies an address, so it is the one
place an address can be guessed. A cross-session target reports `invalid`, the same
answer a vanished one gives. The Orchestrator's own `io.get_port` stays unrestricted.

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

- `SESSION_HOST_RUNTIME_KINDS` = `{agent, standby_tool}` — one per session, shared.
- `PER_REQUEST_RUNTIME_KINDS` = `{subagent, job}` — a fresh one per piece of work.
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

**The handshake.** `request.interface.attach` → `info.interface.attached` carrying the
assigned `interface_id`. It is answered *before* the workspace exists, because a
frontend needs somewhere to receive replies before it can ask for anything else, and
the reply is emitted *after* attachment so it travels through the port it announces.
`InterfaceAttach` carries nothing: an identity a frontend chose would be one it could
forge, so the Orchestrator assigns it exactly as it does for a runtime.

**Outbound traffic takes the port route.** `Orchestrator._publish` sends every outbound
event to each attached interface as an `event` package; `_reply`, the activity echo in
`handle`, `_on_runtime_updated`, and `GatewayEventSink` (via a `publish` callable) all
go through it. `_deliver_to_frontend` unwraps and writes to the output plane, because
that is still the shape a frontend reads — **addressing has moved to ports, only the
carrier is still the old one**, and that method is the single place that changes when
the plane goes.

**A runtime cannot address the frontend.** `_port_within_session` requires both ends to
be runtimes with records. Only the Orchestrator holds interface ports: it observes
runtime traffic and broadcasts it. Leaving this open would let any runtime write to the
user's screen without passing through the one place that can watch what is said.

**Frontends attach at startup.** `GatewayClient.attach()` sends the request and keeps
the returned id (`client.interface_id`); the CLI, the TUI and the test harness all call
it before `init_workspace`, so replies to the workspace request already arrive on the
frontend's own port.

**Inbound is addressed too.** `ORCHESTRATOR_TARGET` (`"orchestrator"`) is a stable
address — stable rather than assigned, because a frontend has to name the orchestrator
before it has been told anything, which is the opposite of an interface id. On attaching,
`GatewayClient` takes a port back to it and sends every request through
`_send`, so inbound traffic is addressed and carries a stated sender.

`_deliver_to_self` unwraps an `event` package and submits it, mirroring
`_deliver_to_frontend` in the other direction. Both are the same transitional shape:
**addressing has moved to ports, the plane still carries the bytes**, and each is the
one place that changes when the plane goes — inbound becomes the Orchestrator's own
inbox.

Attaching stays optional throughout. Not attached, or no orchestrator to hold a port to,
means `_send` submits directly and `_publish` writes to the plane — which is what keeps
a frontend that has not moved over working.

**`NotImplementedError` propagates through `Port.send`.** It subclasses `RuntimeError`,
so it was being caught and reported as `invalid_target` — a lie: the target exists and
was reached, it simply has no handler. That is a gap in the code, not an admission
outcome, so it now reaches whoever wrote the send.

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
