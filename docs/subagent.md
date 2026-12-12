# AIIX subagent system

## 1. Purpose and boundaries

A subagent is a fresh, one-shot agent runtime used for one delegated task. It runs
the normal `AgentRuntime` model/tool loop, but owns a separate transcript inside the
parent session. This keeps investigation, shell output, patches, and intermediate
reasoning out of the main agent's context while allowing a compact result to return
to it.

The principal boundaries are:

- the orchestrator is the only runtime-creation and routing authority;
- runtime work crosses addressed ports as `PortPackage` objects;
- each delegation creates a new, non-persistent `RuntimeObject` containing a fresh
  `AgentRuntime` engine;
- the child and main agent share a session, not a transcript;
- only the main agent can delegate; a subagent cannot create another subagent;
- a subagent is in-process work and is never replayed after a process restart.

"Non-persistent" describes the live wrapper's one-shot lifetime. Its lifecycle
`RuntimeRecord` and nested `AgentRecord` are still written to storage.

## 2. Components and ownership

```text
Orchestrator
  |-- RuntimeRegistry
  |     |-- session Agent Runtime (persistent host)
  |     |-- ShellExecutionRuntime (one shared host)
  |     `-- Subagent Runtime (fresh, one-shot child)
  |
  |-- SubagentService
  |     |-- profile resolution
  |     |-- child AgentRecord creation
  |     |-- TASK/PROCEED/UPDATE inbox handling
  |     |-- final-answer parsing
  |     `-- completion reporting
  |
  `-- SessionService
        `-- one session JSON containing main and child AgentRecords
```

`SubagentService` is the subagent-specific coordinator. It does not implement a
second model loop. `SubagentRuntimeModule` wraps a normal `AgentRuntime` and adds only
the one-shot task boundary and cancellation/close hooks.

The runtime has two ownership relationships:

- `created_by_runtime_id` remains the shared shell execution runtime, because the
  delegate tool executes there and its conduit creates the child;
- `parent_runtime_id` is changed to the main agent runtime when the `TASK` package is
  applied, because that is the runtime the child reports to.

The session is also bound when `TASK` is applied. The shared shell execution runtime
has no session of its own, so neither parentage nor session ownership can be inferred
from the creator.

## 3. Tool and working-area surfaces

The main and delegated agents intentionally advertise different tools:

| Runtime | Advertised tools |
| --- | --- |
| Main agent | `start_subagent` and shell-job controls, plus enabled main tools |
| `coder` | `apply_patch`, `shell_command`, shell-job tools and `yield_control` |
| `operator` | The same local tools except `apply_patch` |
| `code_reviewer`, `explorer` | Operator tools with a mandatory shell inspection guard |
| `internet_researcher` | `web_search`, `web_fetch`, `artifact_read` |

The main agent does not receive `apply_patch`. The subagent registry does not contain
`start_subagent`, which is the recursion guard. The main agent and direct interface
tool surface do not expose `yield_control`; it is an execution lifecycle decision. Both
agents execute their tools through the orchestrator-owned shared
`ShellExecutionRuntime`; the subagent does not own a private shell runtime.

`src/aiix/config/agent_areas.json` is the canonical area catalog used to build the
`start_subagent` schema. An area supplies:

- a stable area name and model-facing description;
- its working-area prompt;
- a maximum model-loop iteration count;
- a maximum number of result characters returned to the parent.

Each area has one audience. ACE renders the role, shared report instructions,
eligible memory, module context and tool guidance. Children report critical
steps, result, references and confidence. A memory module can request a final
section on eligible children. Core removes it before delivering a successful
report. A yielded or failed child contributes no lessons.

## 4. Addressed delegation lifecycle

```text
Main Agent Runtime
  |  TOOL_EXEC(start_subagent), signature = tool-call signature
  v
Shared ShellExecutionRuntime
  |  RuntimeConduit.create_runtime("subagent")
  v
Orchestrator runtime factory
  |  creates fresh RuntimeObject + SubagentRuntimeModule + AgentRuntime
  v
Subagent Runtime inbox
  |  PortPackage {data_type: subagent.task, data: {...}}
  |  creates nested AgentRecord and starts an operation behind a gate
  |
  +-- start acknowledgement returns to the main agent
  |   main agent persists the assistant tool call and tool result, then yields
  |
  `-- after the parent turn and recovery metadata are committed:
      PortPackage {data_type: subagent.proceed, data: {...}}
      gate opens -> child AgentRuntime runs

Subagent completion
  |  BackgroundResult(signature = parent tool-call signature)
  v
Orchestrator
  |  PortPackage {data_type: agent.update, data: RequestResponse(stage=close, ...)}
  v
Main Agent Runtime inbox
     persists role=user, origin=subagent input and resumes inference
```

`SubagentRuntimeModule.PortDataType` is the receiver-owned public enum. It accepts
exactly:

- `TASK` (`subagent.task`): the full delegated-work specification;
- `PROCEED` (`subagent.proceed`): permission to pass the transcript commit gate;
- `UPDATE` (`subagent.update`): a signed report, including a shell-job completion,
  for the running child's safe-checkpoint instruction queue.

A port send reports only mailbox admission. It does not report that the task ran or
succeeded.

### 4.1 Creation and task admission

The delegate handler validates `area`, `task_name`, `task`, and the presence
of a bound runtime conduit. `SubagentService.start()` then:

1. asks the conduit to create a new runtime of kind `subagent`;
2. sends that runtime a `TASK` package addressed by its returned runtime ID;
3. returns a compact `ToolResult` acknowledgement if the inbox accepts the package.

The acknowledgement contains the selected area, task name, child runtime ID, and
`status = "running"`. It is not the result of the delegated work.

If the request is invalid, runtime admission fails, or the child inbox refuses the
`TASK`, delegation fails immediately. Failures after task admission are reported
asynchronously through the normal child completion path.

### 4.2 The transcript commit gate

The delegate `ToolResult` sets `yield_after_append=True` and carries an
`after_append` callback. The main agent first persists the model's tool call and the
start acknowledgement. `AgentTurnExecutor` then finishes the parent turn's recovery
metadata and only afterward invokes the callback, which sends `PROCEED` through the
child's addressed port.

The child operation may already exist, but its worker waits on an internal event
until that package arrives. This establishes the ordering:

```text
parent delegation cause is durable -> child may produce effects or a result
```

It also avoids concurrent whole-session writes before the parent has committed the
tool turn. `SessionService` additionally serializes every session read-modify-write,
because parent and child agents can legitimately write the same session file at the
same time after the gate opens.

Several independent `start_subagent` calls may be admitted in one parent tool turn.
Their start operations are coordinated in the shared tool runtime, and all accepted
children are released after the common parent commit; actual child execution remains
subject to runtime and provider scheduler limits.

## 5. Child construction and execution

Applying `TASK` performs the child-specific setup:

1. reparent the runtime to the requesting main Agent Runtime and bind its session;
2. resolve the requested working area;
3. create a nested `AgentRecord` whose key is the child runtime ID;
4. create a subagent-specific frontend event sink correlated to the originating
   frontend request;
5. start the runtime's only operation with a provider resource claim;
6. wait for `PROCEED`, then call the wrapped `AgentRuntime.run_message()`.

The child inherits the parent model and uses the session workspace. Its credential
selector is derived from that model through the current catalog. Its working-area
prompt, iteration limit, and tool surface come from the selected area; its behavior
and tool-call prompts come from the subagent audience recipe. The child gets no user instruction file or memory tools. A local child
can receive a frozen snapshot of applicable lessons and task matches. The web
researcher receives none. Optional `context_hints` are appended to the delegated task's initial user
message.

Because this is the regular `AgentRuntime` loop, provider translation, canonical
context construction, safe checkpoints, tool confirmation policy, addressed tool
execution, streaming, and cancellation use the same implementations as a main-agent
turn.

## 6. Context and persistence isolation

One `SessionRecord` contains an `agents` map. The main and each child have their own
`AgentRecord.messages` list:

```text
SessionRecord
  |-- main_runtime_id -> main AgentRecord
  |     |-- user request
  |     |-- start_subagent tool call
  |     |-- start acknowledgement (tool_result)
  |     `-- compact subagent completion (role=user, origin=subagent)
  |
  `-- runtime_subagent_* -> child AgentRecord
        |-- backend system/environment context
        |-- delegated task (user)
        |-- detailed tool calls and results
        `-- final child response (agent)
```

The child runtime ID is present in the session's `runtime_ids` and is also the nested
agent key, so it is not repeated inside the record. The compact nested record stores
its `profile`, selected `model`, `parent_runtime_id`, `task_name`, behavioral
configuration, metadata, and complete child transcript. Workspace lives once on the
session, while adapter and credential-selector values are re-derived when loaded.

The separate runtime repository stores only `RuntimeRecord` lifecycle identity and
status. It does not store the model result or exception. The terminal child wrapper
is removed from the live `RuntimeRegistry`, while its terminal `RuntimeRecord` and
nested transcript remain durable and queryable. Runtime retention may later remove
an eligible terminal lifecycle record and operation artifacts; the transcript stays
with its owning session.

The isolation guarantee is contextual, not secret or filesystem isolation. The child
uses the same workspace and model credential as its parent and can modify that
workspace through its allowed tools. What does not cross into the main model context
is the child's detailed transcript.

## 7. Completion and parent continuation

The child prompt asks for a structured final answer. `SubagentService` parses it
for:

- `critical_steps`;
- the primary `result`;
- `references`;
- a confidence value clamped to `0.0` through `1.0`.

If no recognized headings exist, the whole response becomes the result with default
confidence `0.5`. The result text is truncated to the profile's `summary_budget`;
critical steps and references are retained separately.

### 7.1 Detached work and explicit yield

`shell_command(mode="job")` acknowledges a running manager-owned job but does not
set `yield_after_append` when the caller is a subagent. The manifest initially names
that child runtime as its notification target. A completion is delivered through an
addressed `subagent.update`; the regular `AgentRuntime` applies it at a safe
checkpoint and can continue the delegated task with the result.

The child alone decides whether to hand control back early. Its subagent-only
`yield_control` tool accepts a concise `summary` and zero or more active
`handoff_job_signatures`. Its model-facing contract refers only to the current
execution and its caller; the runtime resolves the internal parent relationship. It
validates that every named job belongs to the same session and
was launched by that child. After the successful tool result is appended, its
callback writes a durable `handoff.json` routing override beside each job spool and
the child ends with `status = "yielded"`.

The compact parent report uses `result = "yielded"`; it closes the original
`start_subagent` request and is inference-worthy in the same way as a normal compact
completion. Yield is a successful coordination outcome, not a failed execution. A
job that was not named remains owned by the child, so callers should wait for it or
include it in the explicit handoff before ending the one-shot runtime.

The service produces a `BackgroundResult` containing a compact JSON report. Its
`signature` is the parent's `start_subagent` tool-call signature, its reporter key is
the child runtime ID, and its origin is `subagent`. The orchestrator translates this
to the main receiver's public `AgentRuntimeModule.PortDataType.UPDATE` package with a
`RequestResponse(stage=close)`.

The main runtime applies the update at a safe checkpoint or in a drain-only wake turn:

- the compact report is persisted once with a deterministic information ID;
- it is stored as `role=user, origin=subagent` in the main transcript;
- the matching request signature is closed when it is still present in the transient
  request controller;
- the update is inference-worthy, so the main agent is resumed to interpret it.

The parent-facing role is deliberately `user`. The child authored an `agent` message
in its own transcript, but the same result is input to the parent. Persisting it as an
assistant/agent message in the parent would look like a provider prefill rather than
a new fact that should be answered. `origin=subagent` preserves provenance.

A successful compact report has this logical form:

```json
{
  "runtime_id": "runtime_subagent_...",
  "subagent_area": "coder",
  "task_name": "inspect runtime routing",
  "result": "success",
  "content": "Compact result text",
  "critical_steps": ["Decision-relevant step"],
  "references": ["src/aiix/runtime/subagent.py:550"]
}
```

Failures use `result = "failed"` and concise error content. Work success or failure
travels in this final response; the one-shot executor's terminal runtime status is
`terminated` in either case.

## 8. Frontend projection and streaming

Subagent lifecycle and output are projected through the same addressed frontend
package system as the rest of AIIX. There is no separate event envelope or outbound
queue.

The bracket packages are:

| Frontend data type | Purpose |
| --- | --- |
| `signal.subagent.started` | Child operation was admitted and is beginning |
| `signal.subagent.completed` | Child returned a successful parsed result |
| `signal.subagent.yielded` | Child explicitly handed control and selected jobs to its parent |
| `signal.subagent.failed` | Child setup or execution failed |

Their typed payloads contain the child runtime/type and parent turn/tool
correlation. The packages carry the originating frontend `signature` and the parent
`session_id`; they are non-final observations within the frontend's overall request
lifecycle.

Nested inference, agent-message, tool, and `stream.chunk` packages are observability
output from the child's own `GatewayEventSink`. A `stream.chunk` is only an ordered
piece of stdout/stderr associated with a running signed tool stream. It neither
changes subagent lifecycle nor completes the parent request. Authoritative child
completion is the compact signed `agent.update` described above; the
`signal.subagent.completed` package is its frontend projection, not its transport to
the parent agent.

Session replay reconstructs child start, nested agent/tool activity, and terminal
completed/yielded/failed signals from stored `AgentRecord` data. Yield summary and
job signatures come from the committed `yield_control` tool result. Replay
recovers parent tool correlation from persisted tool results or direct-command
creation metadata. Replay
does not rerun the child.

## 9. Direct core-tool delegation

An interface command can invoke `start_subagent` as a direct core tool without a
main-agent model turn. This is not a second execution path: the orchestrator still
sends `TOOL_EXEC` through the main agent's conduit to the shared shell execution
runtime, which creates and addresses the child exactly as above.

The difference is persistence. The invocation is stored as a session-level
`CommandToolCallRecord`, not as a main-agent tool-call transcript turn. Its
`spawned_runtime_ids` records the child, and the child's metadata records the
creating command call. The command record and child `AgentRecord` are committed
before the direct-call wrapper invokes `after_append` and sends `PROCEED`.

## 10. Cancellation, shutdown, and recovery

### Cancellation

- Explicit runtime cancellation of the child activates its operation token,
  terminates the one-shot wrapper, emits a failed lifecycle signal, and reports a
  failure completion to the parent.
- Cancelling a runtime through `RuntimeRegistry` also cancels operations it sourced
  and recursively cancels runtimes whose `parent_runtime_id` names it.
- Session stop cancels the complete session runtime tree and separately asks the
  shared shell manager to cancel jobs owned by that session.
- Normal completion of the parent delegation turn does not cancel the child. The
  turn deliberately yields before `PROCEED` starts child inference.
- `RUN_STOP` targets an active main-agent operation. During ordinary delegated work
  the main operation has already yielded, so cancelling the child itself requires
  runtime cancellation or session stop.

If a subagent starts a detached shell job, the job is still manager-owned work, not a
child runtime. Its notification initially targets that live child. Only
`yield_control` redirects selected jobs to the main agent, and the redirect is a
separate durable spool file so the detached supervisor cannot overwrite it while
updating its manifest.

### Clean shutdown and process loss

Subagents are in-process workers. A normal orchestrator shutdown requests
cancellation and waits for live runtime wrappers. After an unclean process exit,
startup reconciliation marks every nonterminal subagent `RuntimeRecord` as `lost`.
It never recreates or replays subagent inference, because doing so could repeat model
calls and tool side effects.

For each lost subagent with a valid parent, startup writes one deterministic
`Background work lost` message to the parent transcript with `role=user` and
`origin=subagent`. This records that the outcome is unknown and prevents the durable
conversation from silently implying that work is still running. Startup does not
wake the parent or trigger unsolicited inference; the parent sees the notice on its
next turn. Reconciliation metadata is also attached to the session and child agent.

## 11. Failure boundaries

| Failure point | Result |
| --- | --- |
| Invalid type/task or missing conduit | Immediate failed `start_subagent` tool result |
| Runtime scheduler refuses creation | Immediate failure; newly created engine is stopped |
| `TASK` package is not admitted | Child is cancelled; tool start fails |
| Profile/AgentRecord/operation setup fails after admission | Failed lifecycle signal plus compact failure completion |
| Model/tool loop fails or child is cancelled | Failed lifecycle signal plus compact failure completion |
| Child explicitly calls `yield_control` | Yielded lifecycle signal plus compact successful handoff completion |
| A named job finishes before handoff commit | Handoff is rejected; no false transfer is recorded |
| Completion reaches a missing transient request | Report is still persisted and can wake the parent |
| Process exits with child nonterminal | Runtime becomes `lost`; no replay; deterministic parent transcript notice |

## 12. Architectural invariants

- Never create a reusable subagent pool or attach several tasks to one child runtime.
- Never invoke the child module directly; create it through the orchestrator and send
  `TASK`/`PROCEED` through its addressed port.
- Never treat a port admission result or the start acknowledgement as task success.
- Never copy the detailed child transcript into the main transcript.
- Never give the child `start_subagent` or give the main agent `apply_patch` under the
  current capability split.
- Never infer a subagent yield from detached job launch; only `yield_control` may
  produce the yielded outcome or redirect job ownership.
- Never persist result payloads in `RuntimeRecord`.
- Never replay unfinished child inference during recovery.
- Keep completion correlated by the parent tool-call signature, and keep child
  runtime identity in the payload/reporter field.
- Keep all session read-modify-write operations under `SessionService` serialization.

## 13. Code and verification map

| Concern | Implementation |
| --- | --- |
| Composition and recovery | `src/aiix/bootstrap.py` |
| Delegate schema, acknowledgement, and commit callback | `src/aiix/runtime/delegate_tool.py` |
| Child creation, gate, execution, parsing, completion | `src/aiix/runtime/subagent.py` |
| Receiver data types and wrapper hooks | `src/aiix/runtime/runtime_modules.py` |
| Parent yield and update application | `src/aiix/runtime/agent.py` |
| Explicit yield and job handoff | `src/aiix/runtime/shell_tool.py`, `shell_execution.py` |
| Turn recovery ordering | `src/aiix/orchestration/agent_turn.py` |
| Tool inversion, runtime factory, completion routing | `src/aiix/orchestration/orchestrator.py` |
| Addressed ports and bound conduits | `src/aiix/orchestration/ports.py` |
| Runtime lifecycle/cancellation/recovery index | `src/aiix/runtime/runtime_object.py`, `runtime_registry.py` |
| Areas and prompts | `src/aiix/config/agent_areas.py`, `agent_areas.json`, `config/prompts/areas/`, `config/prompts/behaviors/subagent.md`, `config/prompts/tools/subagent.md` |
| Nested session persistence | `src/aiix/domain/models.py`, `src/aiix/orchestration/session_service.py` |
| Frontend payloads and projection | `src/aiix/orchestration/event_contract.py`, `event_sink.py` |
| Session replay | `src/aiix_interface/protocol.py` |

Focused executable checks:

- `python scripts/test_subagent_context.py` — tool-surface and transcript isolation;
- `python scripts/test_subagent_runtime.py` — one-shot lifecycle and explicit
  cancellation;
- `python scripts/test_subagent_yield.py` — explicit yielded outcome and durable
  detached-job handoff;
- `python scripts/test_multi_agent_session.py` — concurrent parent/child session
  writes;
- `python scripts/test_ports.py` — addressed creation, task admission, and package
  handling;
- `python scripts/test_runtime_recovery.py` — lost-child startup behavior.
