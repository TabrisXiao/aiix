# CanonicalInferenceContext design proposal

Status: implemented as the current canonical context contract.

## 1. Decision

Replace `PreparedModelContext` with a single provider-neutral
`CanonicalInferenceContext` snapshot. Every model inference in aiix should be
prepared into this object before it reaches model routing or a provider adapter.

The object is the boundary between:

1. agent/session state, prompt assembly, memory selection, and tool selection; and
2. model routing plus OpenAI-, Anthropic-, or other provider-specific conversion.

An inference context belongs to exactly one agent and one inference step. A
session containing several agents therefore produces separate contexts for those
agents; their transcripts are never combined implicitly.

`/debug.context.dump` should serialize this object directly for every agent in
the current session as a top-level array. It should not reconstruct a similar
inspection envelope and should not serialize the dedicated provider context.

## 2. Goals

- Give main agents, delegated agents, and future agent types one context shape.
- Make the exact input to model routing inspectable and testable.
- Keep provider-specific message and tool formats out of agent/runtime code.
- Preserve the session and agent identity needed to inspect a context dump.
- Give every message and tool call a provider-neutral information identity and
  parent relationship that survives persistence and context rebuilding.
- Preserve the provenance and order of instructions and memory blocks.
- Resolve agent configuration before the gateway boundary.
- Make provider conversion deterministic and isolated behind adapters.
- Never place raw credential values in the context or its dump.

## 3. Non-goals

- It is not the durable session format. Sessions remain the source of stored
  agent configuration, transcripts, and run history.
- It is not a provider request payload.
- It does not contain cancellation tokens, event sinks, tool handlers, clients,
  SDK objects, or other live runtime state.
- It does not merge multiple agents' transcripts.
- It does not contain model output or usage; those belong to the canonical
  response returned by the gateway.
- It does not contain `run_id`, inference counters, or `task_name`. Run identity
  belongs to runtime/event state; the delegated task name belongs to
  `AgentRecord`, while the actual task content is already present in messages.

## 4. Proposed object model

The canonical types should live in a provider-neutral module such as
`aiix.runtime.inference_context`, not in an OpenAI- or Anthropic-oriented gateway
module.

```python
from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Mapping
from typing import Any, Literal
from types import MappingProxyType

CANONICAL_INFERENCE_CONTEXT_VERSION = 1

MessageRole = Literal["system", "user", "assistant", "tool"]
InstructionKind = Literal[
    "internal_instruction",
    "user_instruction",
    "session_memory",
    "user_memory",
    "long_term_memory",
]


@dataclass(frozen=True, slots=True)
class InferenceOrigin:
    """Session and agent provenance; provider converters do not transmit it."""

    session_id: str
    agent_id: str
    agent_type: str
    workspace: str
    parent_agent_id: str | None = None


@dataclass(frozen=True, slots=True)
class InferenceTarget:
    """Resolved routing properties; credential_name is a reference, never a secret."""

    model: str
    adapter_type: str
    credential_name: str


@dataclass(frozen=True, slots=True)
class InferenceOptions:
    """Provider-neutral generation controls resolved for this inference."""

    max_output_tokens: int | None = None
    temperature: float | None = None
    stop_sequences: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class InstructionBlock:
    """One ordered system-context component with inspectable provenance."""

    kind: InstructionKind
    source: str
    content: str


@dataclass(frozen=True, slots=True)
class InformationMetadata:
    """aiix-owned identity and lineage for one canonical information node."""

    info_id: str
    parent_id: str | None = None


@dataclass(frozen=True, slots=True)
class CanonicalToolCall:
    sys: InformationMetadata
    name: str
    arguments: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )


@dataclass(frozen=True, slots=True)
class CanonicalMessage:
    sys: InformationMetadata
    role: MessageRole
    content: str
    name: str | None = None
    tool_calls: tuple[CanonicalToolCall, ...] = ()


@dataclass(frozen=True, slots=True)
class CanonicalToolDefinition:
    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class CanonicalInferenceContext:
    """Complete provider-neutral input snapshot for one model inference."""

    schema_version: int
    origin: InferenceOrigin
    target: InferenceTarget
    instructions: tuple[InstructionBlock, ...]
    messages: tuple[CanonicalMessage, ...]
    tools: tuple[CanonicalToolDefinition, ...]
    options: InferenceOptions = InferenceOptions()

    def render_system_prompt(self) -> str:
        """Render ordered instruction blocks for adapters requiring one string."""

        return "\n\n".join(
            block.content.strip()
            for block in self.instructions
            if block.content.strip()
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the stable JSON-safe canonical debug representation."""
        ...
```

The dataclasses are frozen to communicate snapshot semantics. Constructors must
also recursively freeze argument and schema mappings (not merely make a shallow
copy), so later mutation of a tool call or registry entry cannot change an
in-flight context. `to_dict()` converts those immutable mappings back to ordinary
JSON objects.

### Information identity and parent relationships

`sys` is aiix-owned metadata. It is unrelated to the `system` message role and
is not emitted to a provider as message content. Every canonical message and
nested tool call is an information node:

- `sys.info_id` is its stable identity. It must be unique within a session and
  must survive persistence, reload, context trimming, and provider conversion.
- `sys.parent_id` is the primary information item this node answers, serves, or
  was created for. It may be `null` for a root item.

`sys` itself is the metadata namespace. Future aiix-owned metadata is added
directly beside `info_id` and `parent_id`; it is not wrapped in another generic
object. Adding a field changes the canonical schema deliberately and is covered
by `schema_version`.

This replaces the specialized `CanonicalMessage.tool_call_id`. Examples:

- an assistant answer has the triggering user message's `info_id` as its
  `parent_id`;
- a tool call has its containing assistant message's `info_id` as its
  `parent_id`;
- a tool-result message has the tool call's `info_id` as its `parent_id`;
- a delegated agent's initial task message may point to the main agent's
  delegation call while still keeping the two transcripts isolated.

The relationship is intentionally a single primary parent, producing a simple
information tree. If aiix later needs multiple semantic relationships, it should
add an explicit `relations` structure rather than overloading `parent_id`.

A parent does not always have to appear in the current context snapshot because
context-window trimming may remove it. The stricter exception is a tool-result
message: its parent tool call must be present whenever a provider protocol
requires the request/result pair in the same inference context.

### Why ordered instruction blocks instead of `system_prompt: str`

`PreparedModelContext` flattens internal prompts, user system instructions, and
memory into one string too early. Ordered blocks retain where each section came
from while remaining provider-neutral. A provider converter can call
`render_system_prompt()` when its API expects one string.

This also makes a context dump useful: reviewers can distinguish an instruction
loaded from `coding_engineer` from session memory without parsing a concatenated
prompt.

### Why routing belongs in the context

The model, adapter type, and credential reference are independently configured
per agent. Capturing their resolved values makes a context a complete snapshot of
what model routing will do. The credential name is safe metadata; the secret
value must only be fetched inside the selected gateway after routing.

### Why raw agent config is excluded

Raw config is preparation input, not inference input. By the time this object is
built:

- instruction names and memory flags have become ordered instruction blocks;
- model settings have become `target`;
- generation controls have become `options`;
- the agent's appended message has become an ordinary canonical user message;
- the selected tool registry has become canonical tool definitions.

Keeping raw config too would duplicate sources of truth and make provider
conversion ambiguous.

## 5. Serialized example

The following represents one inference snapshot for a delegated
`coding_engineer`. Text is shortened only for readability.

```json
{
  "schema_version": 1,
  "origin": {
    "session_id": "sess_72bb4e928c91",
    "agent_id": "agent_52d184a7c80f",
    "agent_type": "coding_engineer",
    "workspace": "C:\\Users\\Tabris\\project\\aiix",
    "parent_agent_id": "agent_main"
  },
  "target": {
    "model": "claude-sonnet-4-6",
    "adapter_type": "anthropic",
    "credential_name": "claude_api_key"
  },
  "instructions": [
    {
      "kind": "internal_instruction",
      "source": "prompt:core_identity",
      "content": "You are aiix, a helpful AI agent assistant."
    },
    {
      "kind": "internal_instruction",
      "source": "prompt:coding_engineer",
      "content": "You are the aiix coding engineer..."
    }
  ],
  "messages": [
    {
      "sys": {
        "info_id": "info_environment_01",
        "parent_id": null
      },
      "role": "system",
      "content": "User's runtime environment:\n- os: Windows\n- current_working_directory: C:\\Users\\Tabris\\project\\aiix",
      "name": null,
      "tool_calls": []
    },
    {
      "sys": {
        "info_id": "info_task_01",
        "parent_id": "info_delegation_call_01"
      },
      "role": "user",
      "content": "Inspect how multi-agent sessions are persisted.",
      "name": null,
      "tool_calls": []
    },
    {
      "sys": {
        "info_id": "info_assistant_01",
        "parent_id": "info_task_01"
      },
      "role": "assistant",
      "content": "I will inspect the session model.",
      "name": null,
      "tool_calls": [
        {
          "sys": {
            "info_id": "call_91fc",
            "parent_id": "info_assistant_01"
          },
          "name": "shell_command",
          "arguments": {
            "command": "rg -n \"class SessionRecord\" src"
          }
        }
      ]
    },
    {
      "sys": {
        "info_id": "info_tool_result_01",
        "parent_id": "call_91fc"
      },
      "role": "tool",
      "content": "{\"tool_name\":\"shell_command\",\"success\":true,...}",
      "name": "shell_command",
      "tool_calls": []
    }
  ],
  "tools": [
    {
      "name": "shell_command",
      "description": "Run a shell command and return its output.",
      "input_schema": {
        "type": "object",
        "properties": {
          "command": {"type": "string"},
          "working_directory": {"type": "string"}
        },
        "required": ["command"]
      }
    }
  ],
  "options": {
    "max_output_tokens": 4096,
    "temperature": null,
    "stop_sequences": []
  }
}
```

The example contains no provider request fields such as Anthropic content-block
types or OpenAI `tool_calls.function`, and it contains no credential value.

## 6. Provider conversion boundary

The model gateway should accept only the canonical object:

```python
class ModelGateway(Protocol):
    def complete(
        self,
        context: CanonicalInferenceContext,
    ) -> ModelResponse:
        ...
```

`RoutingModelGateway` reads `context.target.adapter_type`, selects the adapter,
and resolves `context.target.credential_name` through the secret store. The
selected adapter converts the canonical object into its own dedicated context:

```python
@dataclass(frozen=True, slots=True)
class AnthropicInferenceContext:
    model: str
    max_tokens: int
    system: str | None
    messages: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class OpenAIInferenceContext:
    model: str
    messages: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    max_completion_tokens: int | None
    temperature: float | None
    stop: tuple[str, ...]
```

The dedicated contexts are owned by their adapters. They may use provider terms
and provider-specific validation. Conversion should be pure and separately
testable:

```python
provider_context = adapter.convert_context(canonical_context)
response = adapter.complete(provider_context, credential)
```

For Anthropic, conversion would:

- join ordered instruction blocks into `system`;
- move canonical `system` messages into the provider's system text according to
  the existing aiix rule;
- translate assistant tool calls to `tool_use` blocks;
- use each tool call's `sys.info_id` as the provider tool-use ID;
- translate tool messages to `tool_result` blocks, using `sys.parent_id` as the
  provider tool-use correlation ID;
- translate canonical tool definitions to Anthropic tool schemas;
- map `max_output_tokens` to `max_tokens`.

For OpenAI, conversion would:

- emit the rendered instructions as the leading system/developer message chosen
  by that adapter;
- retain supported conversation roles;
- translate tool calls to OpenAI function-call objects, using each call's
  `sys.info_id` as its call ID;
- translate a tool-result message's `sys.parent_id` to OpenAI's
  `tool_call_id`;
- translate canonical tool definitions to OpenAI function tools;
- map provider-neutral options to supported OpenAI fields.

No provider converter may modify the canonical object.

## 7. Preparation flow

```text
SessionRecord + AgentRecord
        |
        | select one agent's config, transcript, model target, and tools
        v
AgenticContextEngineer.prepare_context(...)
        |
        v
CanonicalInferenceContext
        |
        | RoutingModelGateway selects context.target.adapter_type
        v
Provider adapter.convert_context(...)
        |
        v
AnthropicInferenceContext / OpenAIInferenceContext / future provider context
        |
        v
Provider SDK request
```

For every loop iteration, `AgentRuntime` creates a new snapshot. Tool results
added between model calls therefore produce a new canonical context rather than
mutating the prior one. Run IDs and inference counters remain in runtime/event
state and are not part of model context.

Main and delegated agents follow exactly the same path. Their only differences
are their `AgentRecord`, prompt chain, transcript, selected tools, and runtime
properties.

## 8. Required invariants

Construction should fail before gateway routing when any invariant is violated:

- `schema_version` is the current supported version.
- Session and agent IDs are non-empty.
- Target model, adapter type, and credential reference are non-empty.
- Instruction block order is stable and block content is non-empty.
- Message roles are from the canonical role set.
- Every message and tool call has a non-empty `sys.info_id`.
- Information IDs are unique within a session.
- `sys.parent_id` never points to the node's own `sys.info_id`.
- Every included tool-result message references a preceding included tool call
  through `sys.parent_id` when required by the target provider.
- Tool names are unique and tool schemas are JSON-serializable.
- Runtime-only tool policy such as `requires_confirmation` is excluded; it stays
  in the tool registry and is applied after the model requests a tool.
- The context contains messages from only `origin.agent_id`.
- No raw secret or provider client object is present.

Provider adapters perform their own additional validation after conversion.

## 9. Serialization and debug dumping

`CanonicalInferenceContext.to_dict()` should be an explicit stable serializer,
not an incidental `dataclasses.asdict()` call. It should:

- use the exact field names shown in the example;
- serialize tuples as JSON arrays;
- serialize literal/enum values as strings;
- copy nested dictionaries;
- never look up or include a credential value;
- reject values that are not JSON-safe.

`/debug.context.dump` should call the same context factory used by
`AgentRuntime` for every agent in the active session, then write the resulting
`canonical_context.to_dict()` values as a top-level JSON array. Each item should
use the example shape directly—without a second `prepared_context` wrapper,
session inspection envelope, provider context, or `provider_request`.

An optional future provider-debug command can be separate and explicitly named,
for example `/debug.provider-context.dump`. That command should not change the
canonical dump contract.

## 10. Migration outline

1. Add the canonical types and validation in a provider-neutral module.
2. Move or replace `ModelMessage`, `RequestedToolCall`, and `ToolDefinition` with
   canonical equivalents; temporary import aliases can reduce churn.
3. Persist `InformationMetadata` with each `MessageRecord` and tool call so
   `info_id` and `parent_id` remain stable across turns and reloads. Existing
   `message_id` becomes `sys.info_id`; specialized `tool_call_id` becomes the
   tool-result message's `sys.parent_id`.
4. Change `AgenticContextEngineer.prepare_context` to accept resolved origin,
   target, transcript, tools, and options and return
   `CanonicalInferenceContext`.
5. Change `AgentRuntime` to build one context per inference iteration and call
   `model_gateway.complete(context)`.
6. Change routing and provider gateways to convert from the canonical object.
7. Change triage and any other direct model caller to use the same canonical
   boundary so no inference path bypasses it.
8. Change `/debug.context.dump` to serialize every current session agent's
   canonical object directly as a top-level array.
9. Add round-trip serialization, invariant, provider-conversion, main-agent,
   subagent-isolation, and context-dump tests.
10. Remove `PreparedModelContext`, `complete_for_session`, and the former debug
   inspection envelope after every caller has migrated.

## 11. Review questions

1. Should `workspace` remain in `InferenceOrigin` for diagnostics, or should all
   workspace knowledge exist only in the environment system message?
2. Should generation defaults such as `max_output_tokens` be resolved before the
   canonical boundary, making conversion fully reproducible, or may adapters
   supply defaults while converting?
3. Should triage be represented as a synthetic session agent so its inference
   has ordinary origin IDs, or should `InferenceOrigin` support a system-owned
   inference kind?
4. Do we want instruction provenance in v1, or should v1 keep a single flattened
   `system_prompt` for a smaller migration?
5. Should provider-specific context dumping exist at all, and if so, how should
   potentially sensitive provider fields be redacted?

## 12. Direct interface tool-call command

Status: implemented in the session schema, core orchestration service, and
shared interface protocol.

### 12.1 Decision

Add a dynamic Interface Protocol command family:

```text
/core.tool_call.<tool_name> <arg1> <arg2> ...
```

The command directly invokes any tool registered in the core execution
registry. It does not ask a model to produce a tool call and does not run through
`AgentRuntime`. The command call is nevertheless recorded durably in the current
session JSON so tool activity and any agents it creates can be recovered
together.

Example:

```text
/core.tool_call.shell_command "git status" "C:\work\repo"
```

For the current `shell_command` schema, this becomes:

```json
{
  "command": "git status",
  "working_directory": "C:\\work\\repo"
}
```

### 12.2 Core tool visibility is authoritative

`<tool_name>` must match a `ToolDefinition.name` in the complete orchestrator
execution registry. This command surface is intentionally independent from the
smaller tool set prepared for a model inference. For example, even though the
main model agent is not given `apply_patch`, a user may invoke it explicitly
through `/core.tool_call.apply_patch`.

If the suffix does not match an implemented core tool, dispatch returns the normal
Interface Protocol error:

```json
{
  "status": {
    "ok": false,
    "code": "UNKNOWN_COMMAND"
  }
}
```

The error should use the existing unknown-command wording. It should not reveal
hidden executor tools through a distinct `UNKNOWN_TOOL` response.

#### Listing available tool calls

Add a companion discovery command:

```text
/core.list_tool_call
```

It lists every tool in the authoritative core execution registry, using the
same discovery result as `/core.tool_call.<tool_name>`. Per-agent model tool
visibility does not filter this explicit user-command surface.

The human-readable output includes one callable command signature per tool:

```text
Available tool calls:
  /core.tool_call.apply_patch <patch>
  /core.tool_call.call_subagent <subagent_type> <task_name> <task> [context_hints]
  /core.tool_call.shell_command <command> [working_directory]
```

Required positional fields use `<name>` and optional fields use `[name]`. Their
order follows the positional mapping rule in Section 12.3.

The structured response uses `TOOL_CALLS_LISTED` and includes enough schema
information for a CLI, TUI, or future client to render richer help without
reconstructing it:

```json
{
  "agent_id": "agent_main",
  "tools": [
    {
      "name": "shell_command",
      "description": "Execute one local shell command and capture its output.",
      "command": "/core.tool_call.shell_command",
      "positional_arguments": [
        {"name": "command", "required": true, "type": "string"},
        {"name": "working_directory", "required": false, "type": "string"}
      ],
      "input_schema": {
        "type": "object",
        "properties": {
          "command": {"type": "string"},
          "working_directory": {"type": "string"}
        },
        "required": ["command"]
      }
    }
  ]
}
```

`/core.list_tool_call` accepts no arguments. Supplying any returns
`INVALID_ARGUMENT`. It is read-only discovery: it does not execute a tool, add a
`CommandToolCallRecord`, create an agent run, or change any agent transcript.

### 12.3 Positional argument parsing

The interface parses the command tail with a platform-independent quoted-token
lexer. Whitespace separates arguments; single and double quotes preserve spaces;
backslash escaping is handled by the lexer rather than by the local shell.

Positional tokens map to tool input properties in this order:

1. property names listed in the JSON Schema `required` array, in that order;
2. remaining names from `properties`, preserving schema declaration order.

Omitted optional properties are absent from the argument object. Missing
required arguments or extra positional arguments return `INVALID_ARGUMENT` and
the tool is not executed.

Each token is coerced using its property's JSON Schema:

- `string`: preserve the token as text;
- `integer`: parse a base-10 integer;
- `number`: parse a JSON-compatible number;
- `boolean`: accept `true` or `false`, case-insensitively;
- `null`: accept `null`;
- `array` or `object`: parse the token as JSON;
- `enum`: parse by the declared base type, then require membership in `enum`.

Invalid coercion returns `INVALID_ARGUMENT` before execution. Schema constraints
that are not meaningful for positional decoding remain the tool handler's
responsibility. A future extension may add named `key=value` arguments, but v1
has one unambiguous positional form.

### 12.4 Direct execution boundary

The resolved call goes to a core-owned direct tool-call service. That service:

1. resolves the active session and user-facing agent;
2. obtains that agent's provided tool definitions;
3. checks the requested name against those definitions;
4. creates a durable session-level `CommandToolCallRecord` with status
   `running`;
5. builds an ephemeral `ToolExecutionContext` with the agent's workspace, safe
   configuration references, session ID, agent ID, and command-call ID;
6. executes the registered handler;
7. updates the durable record with the normalized `ToolResult`, completion time,
   terminal status, and any nested agent IDs created by the tool.

The interface response should use `TOOL_CALL_COMPLETED` or `TOOL_CALL_FAILED`
and include:

```json
{
  "command_call_id": "cmdtool_84bf1a",
  "tool_name": "shell_command",
  "arguments": {
    "command": "git status",
    "working_directory": "C:\\work\\repo"
  },
  "result": {
    "tool_name": "shell_command",
    "success": true,
    "return_code": 0,
    "output": {},
    "error": null
  },
  "session_recorded": true,
  "agent_transcript_recorded": false,
  "spawned_agent_ids": []
}
```

The direct service may use the orchestrator's executor registry only after the
agent-visibility check succeeds.

### 12.5 Session persistence and canonical-context isolation

The session JSON gains a first-class ordered `command_tool_calls` collection.
This is separate from every agent's `messages` and `runs` collections:

```json
{
  "session_id": "sess_72bb4e928c91",
  "main_agent_id": "agent_main",
  "agents": {},
  "command_tool_calls": [
    {
      "command_call_id": "cmdtool_84bf1a",
      "agent_id": "agent_main",
      "tool_name": "call_subagent",
      "arguments": {
        "subagent_type": "coding_engineer",
        "task_name": "inspect persistence",
        "task": "Inspect how session records are saved."
      },
      "status": "completed",
      "requested_at": "2026-08-09T16:30:00Z",
      "completed_at": "2026-08-09T16:30:12Z",
      "result": {
        "tool_name": "call_subagent",
        "success": true,
        "return_code": null,
        "output": {
          "agent_id": "agent_9d31aa"
        },
        "error": null
      },
      "spawned_agent_ids": ["agent_9d31aa"]
    }
  ]
}
```

The command record is durable operational history, but it is not conversation
information. The direct-command wrapper therefore must not:

- create a `CanonicalMessage` or `CanonicalToolCall` for the invoking agent;
- allocate message `sys.info_id` or `sys.parent_id` values for the wrapper;
- call `SessionService.save_message` or `save_messages` for the invoking agent;
- create a synthetic invoking-agent run merely to execute the wrapper;
- append the command or its `ToolResult` to the invoking agent's transcript;
- inject the `CommandToolCallRecord` into that agent's
  `CanonicalInferenceContext`.

The session is consulted for agent identity, permitted tools, workspace, tool
configuration, and durable command history. A tool may still perform its own
documented domain side effects, including creating agents and agent runs.

#### `call_subagent` behavior

When the direct command invokes `call_subagent`, it receives the current session
ID, the active agent ID as `parent_agent_id`, and `command_call_id` as its durable
origin. The subagent must be created inside the same `SessionRecord`, exactly as
it is for a model-originated delegation. Its complete `AgentRecord`—properties,
messages, runs, metadata, parent ID, and task name—is stored under
`session.agents`.

The command record stores the new agent ID in `spawned_agent_ids`, and the nested
agent metadata stores an origin link such as:

```json
{
  "created_by": {
    "kind": "command_tool_call",
    "command_call_id": "cmdtool_84bf1a"
  }
}
```

This gives bidirectional traceability without fabricating a main-agent assistant
message or tool-result message. Since `/debug.context.dump` emits one canonical
context per session agent, the newly created subagent context appears in later
dumps. The session-level `CommandToolCallRecord` itself does not appear inside
any canonical inference context.

This keeps the canonical inference boundary unchanged:

```text
Interface command
    -> direct core tool-call service
    -> session.command_tool_calls
    -> ToolResult -> InterfaceResponse

                         -> nested AgentRecord (when the tool creates an agent)

Agent transcript -> CanonicalInferenceContext -> model gateway
```

The operational record and agent transcripts share a session file but remain
different context sources.

### 12.6 Concurrency and errors

- Reject the command while an agent run is active so direct workspace mutation
  cannot race a model-driven tool call.
- A missing session returns `COMMAND_FAILED`.
- An unknown or unregistered tool returns `UNKNOWN_COMMAND`.
- Tokenization, arity, or coercion failures return `INVALID_ARGUMENT`.
- Handler failures return `TOOL_CALL_FAILED` with the normalized `ToolResult`.
- Tool exceptions are normalized into a failed `ToolResult`; they must not crash
  the interface loop.
- A process interruption may leave a record in `running`; session recovery marks
  such records `interrupted` rather than discarding them.

### 12.7 Required tests

- `/core.list_tool_call` lists every registered core execution tool in stable
  name order and exposes positional signatures and schemas;
- `/core.list_tool_call` is not filtered by per-agent model tool visibility and
  rejects arguments;
- listing tools does not change session JSON, messages, runs, or canonical
  contexts;
- a provided tool is dynamically recognized and executed;
- an unregistered tool returns `UNKNOWN_COMMAND`;
- quoted strings and optional positional fields map correctly;
- integer, number, boolean, object, array, null, and enum coercion are covered;
- missing, extra, and malformed arguments return `INVALID_ARGUMENT` without
  calling the handler;
- a handler failure produces `TOOL_CALL_FAILED`;
- an active run prevents direct execution;
- a direct ordinary tool call adds exactly one `CommandToolCallRecord` while
  leaving invoking-agent message and run counts unchanged;
- invoking `call_subagent` adds one command record and one nested `AgentRecord`
  with its transcript and runs in the same session file;
- command records never appear in an agent's canonical messages;
- after `call_subagent`, `/debug.context.dump` gains the nested agent's canonical
  context while the invoking agent's canonical messages remain unchanged.
