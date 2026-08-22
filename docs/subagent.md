# AIIX Subagent Runtime

## Purpose

A subagent performs bounded specialist work in an isolated transcript while the
session's main agent remains available. Subagents are one-shot RuntimeObjects,
owned by the orchestrator and stored as nested agents in the parent session.

The main agent exposes only `start_subagent`; the former blocking delegation
contract does not exist.

## Asynchronous lifecycle

```text
main agent -> start_subagent(task)
           -> orchestrator creates one Subagent Runtime
           <- context-only start result with runtime_id
main Agent Runtime commits the tool turn and yields

Subagent Runtime runs independently
           -> submits a role=agent, origin=subagent session message
           -> orchestrator routes it to the session's main Agent Runtime
           -> the message triggers a new inference
           <- exactly one main-agent response
```

`start_subagent` returns immediately:

```json
{
  "tool_name": "start_subagent",
  "success": true,
  "output": {
    "subagent_type": "coding_engineer",
    "task_name": "inspect runtime routing",
    "runtime_id": "runtime_subagent_123",
    "status": "running"
  }
}
```

This result is appended to the parent transcript to satisfy the provider's tool
call/result pairing. It does not cause another inference. The main runtime closes
the current request with `RunResponse.mode = "yielded"` and returns to idle.

The subagent worker is released only after that start result and the parent turn's
recovery metadata are durable. This commit gate prevents concurrent parent and
child session writes from overwriting one another.

## Completion as ordinary runtime input

The subagent does not send model-authored source or target runtime IDs. It calls a
trusted `RuntimeInputSink` with:

- `session_id` for ownership and routing;
- canonical `role = "user"`;
- `origin = "subagent"` for provenance;
- a deterministic `info_id` for idempotent persistence;
- compact completion content.

The orchestrator knows the session's main Agent Runtime and constructs an ordinary
`request.run.message`. If the main runtime is idle, this starts a new operation. If
it is already active, the request enters its safe-checkpoint instruction mailbox.
Either path triggers inference exactly once after the input is applied.

A successful completion has compact content similar to:

```json
{
  "runtime_id": "runtime_subagent_123",
  "subagent_type": "coding_engineer",
  "task_name": "inspect runtime routing",
  "result": "success",
  "content": "The routing boundary is implemented in RuntimeInput and Orchestrator.",
  "critical_steps": ["Traced the session input path."],
  "references": ["src/aiix/orchestration/orchestrator.py"]
}
```

Failures use the same message path with `result = "failed"` and concise failure
content. RuntimeRecord remains lifecycle-only and never stores this result.

## Conversation roles and origins

AIIX persists a small canonical vocabulary:

| Role | Origins | Meaning |
| --- | --- | --- |
| `agent` | `agent` | Text this runtime produced itself |
| `user` | `user`, `subagent`, `tool` | External input or a tool/runtime result |
| `system` | `system` | Backend-supplied instruction/context |

`kind = "tool_result"` distinguishes synchronous function output from an ordinary
role=user runtime message. Provider gateways map `agent` to their assistant role
and native tool-result messages to the provider's required function-output form.
Gateways that require alternating user/agent turns merge adjacent projected roles;
the canonical persisted messages remain separate.

Roles are therefore *transcript-relative*. The same subagent report is role=agent in
the subagent's own transcript, where the subagent authored it, and role=user in the
parent's, where the parent receives it. Only `origin` is absolute.

This matters beyond bookkeeping: a role=agent completion projects to an assistant
message sitting last before the parent's next inference, which providers read as a
prefill to continue rather than a turn to answer. The parent would resume writing the
subagent's report instead of responding to it.

Because `agent` and `user` cannot express provenance on their own, the gateway
projection prepends an `[origin: <name>]` tag to any ordinary message whose origin is
not `user`, `agent`, or `system` (see `project_message_content`). Tool results are
exempt — the provider's native call/result pairing already identifies them. Persisted
messages never carry the tag; it exists only in the provider-facing projection.

## Context isolation

- Every subagent owns a nested `AgentRecord` and transcript inside the parent
  session.
- Its shell and `apply_patch` churn never enters the main transcript.
- Only the start acknowledgement and compact completion message cross the
  boundary.
- The subagent tool registry excludes `start_subagent`; recursive delegation is
  unsupported.
- The subagent inherits the parent workspace and provider credentials, but uses
  its configured prompt chain and has memory disabled.

## Ownership, status, and cancellation

- The orchestrator owns the main, shared `ShellExecutionRuntime`, and subagent
  `RuntimeObject` instances. Shell jobs are signature-keyed managed work inside the
  shared runtime, not `RuntimeObject` instances.
- A subagent is one-shot: it becomes terminal after its single task and is removed
  from the live registry while its lifecycle RuntimeRecord remains durable.
- The returned runtime ID is for status, cancellation, observability, and debug
  correlation. The parent need not poll it to receive completion.
- Ending or interrupting the parent request does not implicitly terminate an
  already-started subagent. Explicit runtime cancellation terminates it.

## Background tool jobs

Detached shell jobs use the same continuation rule:

1. `shell_command(mode="job")` returns its originating signature and the tool turn
   is appended.
2. The current agent turn yields without another inference.
3. The durable job supervisor completes and submits a role=user, origin=tool
   runtime input containing concise status and bounded output.
4. That request wakes the main Agent Runtime and produces one response.

Shell completion notifications remain durable in the signature-keyed job manifest.
Deterministic information IDs and `save_message_once` make recovery delivery
idempotent. `session_id` records ownership and recovery routing; it is not part of
the job identity.

## Implementation routing

- Tool schema and context-only start result: `src/aiix/runtime/delegate_tool.py`
- Subagent creation, worker, parsing, and completion input:
  `src/aiix/runtime/subagent.py`
- General background input record: `src/aiix/runtime/runtime_input.py`
- Append/yield behavior and canonical persistence: `src/aiix/runtime/agent.py`
- Session routing and inference wake-up: `src/aiix/orchestration/orchestrator.py`
- Provider role projection: `src/aiix/runtime/model_gateway.py` and
  `src/aiix/runtime/anthropic_gateway.py`
- Shell-job analogue and durable completion delivery:
  `src/aiix/runtime/shell_execution.py`
- Regression coverage: `scripts/test_subagent_context.py`,
  `scripts/test_subagent_runtime.py`, and `scripts/test_async_runtime_inputs.py`
