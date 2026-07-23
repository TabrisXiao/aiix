# Orchestration Layer Refactor — Plan

Status: **approved, decisions locked** (see §7). This plan renames the application
core to an **orchestration layer** and folds the interface-protocol responsibilities
into it so the orchestration owns one bidirectional gateway conduit (`InterfaceIO`).
A frontend is reduced to *parse input → contract* and *render contract → text*.

---

## 1. Why

Today the system is two cooperating halves with duplicated machinery:

- **Backend** (`aiix.application.core.ApplicationCore`) — hosts the runtime and
  services; receives already-parsed requests via `handle()`, replies via an
  injected `OutputChannel`; transport is framed stdio (`boundary/stdio_server.py`).
- **Interface** (`aiix_interface.InterfaceProtocol`) — the *client* half: launches
  the backend subprocess, speaks framed stdio, owns correlation/run-state,
  input classification, commands, secrets, and the queue conduit `InterfaceIO`.
- **Frontend** (`aiix/cli.py`) — pure presentation over the interface layer.

Two problems this refactor targets:

1. **Naming.** "Application core" is ambiguous vs. the broader "application" and
   the runtime. Rename to **orchestration** (the layer that orchestrates services
   + runtime + I/O).
2. **Two half-protocols.** `OutputChannel`+`handle()` on one side and
   `InterfaceIO`+correlation on the other are two spellings of the same gateway
   contract. Unify them: the **orchestration owns one `InterfaceIO`** that carries
   the gateway contract in *both* directions. The frontend only formats and renders.

## 2. Target shape

Single process. The frontend and the orchestration run in one process and share an
in-memory `InterfaceIO`. There is **no subprocess and no framed stdio** on the run
path (decision **[D1]**).

```mermaid
flowchart LR
    subgraph FE["Frontend (presentation only)"]
        P["parse: user text/keys -> contract request"]
        R["render: contract event -> text/widgets"]
    end
    subgraph ORCH["Orchestration layer (one process)"]
        GW["Dispatch loop<br/>(reads emergency, then input)"]
        SVC["Session / Run / Memory / Secret services"]
        RT["Agent Runtime (run-worker thread)"]
        TX["Tool executor threads<br/>(hold live subprocess handles)"]
    end
    IO(["InterfaceIO<br/>input · emergency · output — gateway contract, both ways"])
    P -->|put_input / put_emergency| IO
    RT -->|request.tool.exec put_input| IO
    IO -->|read_next| GW
    GW --> SVC
    GW -->|dispatch run| RT
    GW -->|dispatch tool.exec| TX
    TX -->|result -> pending waiter| RT
    GW -->|emit_control / emit_stream| IO
    IO -->|poll_output| R
```

Core idea: **`InterfaceIO` is the single seam.** Everything the orchestration
receives (user requests, runtime→orchestration tool requests, emergency interrupts)
arrives on the IO input planes; everything it produces (signals, events, stream
frames, final responses) leaves on the IO output plane. Every message carries a
`source` signature naming which module produced it.

### 2.1 Module moves / renames

| Now | After |
| --- | --- |
| `aiix/application/core.py` (`ApplicationCore`) | `aiix/orchestration/orchestrator.py` (`Orchestrator`) |
| `aiix/application/session_service.py`, `run_service.py` | `aiix/orchestration/session_service.py`, `run_service.py` |
| `OutputChannel` + `CoreRuntimeEventSink` | `aiix/orchestration/event_sink.py` (`GatewayEventSink`, writes to `InterfaceIO`) |
| `aiix_interface/io.py` (`InterfaceIO`) | `aiix/orchestration/io.py` — the shared gateway conduit owned by orchestration |
| `aiix_interface/protocol.py` (`InterfaceProtocol`) | **dissolved**: correlation/run-state/dispatch → `Orchestrator`; contract-building + blocking startup → `aiix_interface/gateway_client.py` (`GatewayClient`); input classification/commands/secrets → stay frontend-side (**[D3]**) |
| `aiix/boundary/stdio_server.py`, `stdio_transport.py` | **retired** from the run path (**[D1]**). Files may remain unused for a possible future external-UI bridge but are not wired in. |
| `aiix/main.py` (stdio entry) | runs the in-process orchestrator, or is folded into the CLI entry |
| `aiix/cli.py` | frontend: parse→contract + render; shares the orchestration's `InterfaceIO` via `GatewayClient` |

`aiix/application/` is retired as a package; its services move under
`orchestration/` (class names unchanged). Importers updated: `runtime/agent.py`,
`runtime/subagent.py`, `bootstrap.py`, scripts, tests.

## 3. `InterfaceIO` as the gateway conduit

`InterfaceIO` gains a third plane and a symmetric contract:

- **input plane** — normal inbound gateway requests: frontend user turns **and**
  runtime→orchestration tool-exec requests. FIFO.
- **emergency plane** — highest-priority inbound control: `request.run.stop`
  (interrupt the run + kill its live shell subprocesses). The dispatch loop drains
  emergency **before** input on every tick, so a stop always preempts a queued
  message. Separate high-priority queue (decision **[D4]**).
- **output plane** — outbound gateway messages (signals, events, stream frames),
  drained by the frontend renderer.

API (sketch):

```python
# inbound (producers: frontend, agent_runtime)
io.put_input(message: dict)          # contract envelope dict
io.put_emergency(message: dict)      # high-priority control
io.close_input()
io.read_next(timeout=None) -> dict | None   # emergency-first; None at EOF

# outbound (producer: orchestrator; consumer: frontend)
io.emit_control(message: dict)       # signals + events (was emit_event)
io.emit_stream(headers, content)
io.poll_output(block, timeout) -> IOMessage | None
io.drain_output() -> list[IOMessage]
```

`read_next` returns any emergency item first (non-blocking check), otherwise blocks
on input while re-checking emergency on a short tick. `close_input` enqueues an EOF
sentinel; `read_next` returns `None` so the dispatch loop can exit.

Every inbound message is a gateway envelope with `source` set by its producer:
`frontend` or `agent_runtime`. Outbound messages keep `source` (`orchestrator`,
`agent_runtime`, `subagent`).

> Input is now a **contract dict**, not a raw line. Raw-line classification
> (`/cmd`, `!shell`, plain text) stays in the frontend, which emits the resulting
> contract request (**[D3]**).

## 4. Runtime as an orchestrated thread + full tool inversion

- **Dispatch.** `request.run.message` → orchestrator validates, replies
  `signal.accepted`/`signal.busy`, spawns the run worker (one active run/session),
  threading a `CancellationToken` into it.
- **Events out.** The run worker's `GatewayEventSink` writes gateway events to
  `io.emit_control` / `io.emit_stream` with `source: "agent_runtime"`.
- **Tool requests in (full inversion, [D2]).** The runtime no longer executes tools
  in-thread. When it needs a tool, it calls a `ToolGateway`, which:
  1. builds `request.tool.exec` (`source: "agent_runtime"`, a fresh `exec_id`,
     `tool_name`, `arguments`, `tool_call_id`, `session_id`, `run_id`),
  2. registers a pending waiter keyed by `exec_id`,
  3. `io.put_input(exec_request)` and blocks on the waiter.

  The dispatch loop picks up `request.tool.exec` and spawns a **tool-executor
  thread** that runs the tool via the orchestrator-owned tool registry, streams
  stdout/stderr via `io.emit_stream`, records any live subprocess handle under the
  run, and on completion fills the pending waiter → unblocking the run worker.
  Because the executor runs on its own thread, the dispatch loop is never blocked
  and can still service emergency input mid-tool.
- **Emergency stop.** `request.run.stop` on the emergency plane fires the run's
  `CancellationToken` **and** terminates any live subprocess handles recorded for
  that run, so a running shell command is killed even mid-flight.
- **Subagents.** The delegate tool executes as a `request.tool.exec` like any other
  tool; the subagent runtime it spawns uses the same `ToolGateway`, so its shell
  calls invert through IO too. Subagent observability events keep flowing through
  the parent run's event sink (`source: "subagent"`), unchanged.

The tool *registry* (execution) moves to the orchestrator; the runtime keeps only
tool **definitions** (schemas) to advertise to the model.

## 5. Contract / doc changes (`ui-backend-contract.md`)

- Describe the boundary as the **`InterfaceIO` gateway conduit** with three planes
  (input, emergency, output); note framed stdio is retired from the run path.
- Add **`source`** semantics to the envelope section: enumerated producers,
  required on inbound messages.
- Add the **emergency control** class: `request.run.stop` is an emergency-plane
  request with preemptive, mid-run handling (cancels the run and kills live shell
  subprocesses); document the ordering guarantee.
- Add `request.tool.exec` as the **internal orchestration↔runtime** contract
  (runtime → orchestrator), marked internal / not part of the external UI surface.
- Keep all existing `request.*`/`signal.*`/`event.*` names and semantics.

Also update `spec.md` §6.2 / §13 and `interface-protocol.md` for the naming
(application core → orchestration) and the single-process, IO-as-seam shape.

## 6. Phased implementation

1. **Scaffold `aiix/orchestration/`**: move `session_service.py`, `run_service.py`;
   add `io.py` (promoted `InterfaceIO` + emergency plane + `read_next`).
2. **`GatewayEventSink`** (`event_sink.py`): IO-backed sink, same event coverage,
   `source: "agent_runtime"`.
3. **`ToolGateway` + inversion**: runtime executes tools via the gateway; add
   `request.tool.exec` producer + orchestrator executor threads + pending waiters +
   live-subprocess kill.
4. **`Orchestrator`** (`orchestrator.py`): dispatch loop reading `InterfaceIO`
   (emergency-first), folding `ApplicationCore._dispatch` + run/exec management.
5. **`GatewayClient`** (`aiix_interface/gateway_client.py`): frontend-side thin
   client — build contract requests, blocking startup (status + create session),
   send conversation/emergency; input classification stays in `commands.py`.
6. **Frontend split**: `cli.py` constructs the orchestrator + shared `InterfaceIO`
   in-process, runs the dispatch loop on a thread, and renders output. Commands /
   `!terminal` / secrets stay frontend-local.
7. **Bootstrap / main**: `build_application` unchanged for services; add tool
   registry ownership on the orchestrator; `main.py` runs the in-process app.
8. **Docs**: `ui-backend-contract.md` (§5), `spec.md`, `interface-protocol.md`.
9. **Scripts + smoke tests**: rewrite `scripts/*` that used stdio/subprocess to
   drive the in-process orchestrator through `InterfaceIO`.

Keep the smoke scripts green between phases.

## 7. Decisions (locked)

- **[D1] Process topology.** Single process; drop stdio. Frontend + orchestration
  share the in-memory `InterfaceIO`. Framed stdio retired from the run path.
- **[D2] Tool execution.** Full inversion: the runtime asks the orchestrator to run
  tools via `request.tool.exec` over `InterfaceIO` and blocks for the result;
  execution + live-subprocess kill live in the orchestrator.
- **[D3] Local commands.** Frontend-local: the frontend classifies raw input and
  only sends contract requests; `/help`, `/api`, `!shell` never touch the runtime.
- **[D4] Emergency plane.** Separate high-priority queue drained fully before the
  normal input queue on every dispatch tick.
