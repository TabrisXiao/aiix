# Progressive Tool Exposure Design

## 1. Purpose

This document defines `Progressive Tool Exposure` (`PTE`) for the `aiix` agent runtime.

The goal is to avoid exposing the whole tool catalog to the active agent at once. Instead, the runtime should:

- keep a small default tool surface
- maintain a lightweight internal note about the chat
- expand tool exposure only when the current agent or the triage layer decides it is needed
- keep the activated tool sets active until a later triage changes them

This design uses three internal control tools:

- `start_note`
- `update_note`
- `triage`

## 2. Important Distinction

`aiix` already has a first-turn runtime triage layer. That layer should stay.

This design distinguishes between two different triage paths:

- `initial runtime triage`
  - runs only at the beginning of a new chat
  - selects the first agent category and the initial tool sets
- `triggered triage`
  - happens later when the active agent calls the `triage` tool
  - reassigns the session to the most appropriate agent and tool sets based on the current internal note and the agent's triage message

So `PTE` does not remove the existing first-turn triage layer. It adds a persistent internal-note layer and a later re-triage path.

## 3. Core Idea

The runtime should maintain a session-level internal note.

When the note is empty:

- the active agent receives `start_note`
- the agent is expected to call `start_note` early in the conversation
- the runtime persists the returned note
- the runtime injects the persisted note into later context

When a note already exists:

- `start_note` is removed
- `update_note` is exposed instead
- the agent compares the current session state with the existing note
- the agent calls `update_note` with the refreshed values when needed

When the active agent believes the current agent profile or tool sets are not enough:

- it calls `triage`
- the runtime invokes the triage layer again
- the triage layer selects the best next agent category and the minimal tool sets needed
- those tool sets remain active for the rest of the chat until another `triage` happens

## 4. Design Goals

- keep the default tool surface narrow
- keep the internal note simple and cheap to maintain
- preserve the existing first-turn triage layer
- support later re-triage driven by the active agent
- let the runtime persist active tool sets across turns
- expose only the minimal additional tool sets needed after triage
- keep category selection backend-owned

## 5. Internal Note Model

The session should have a dedicated internal note record.

Recommended field on `SessionRecord`:

- `internal_note: dict[str, Any]`

Recommended shape:

```json
{
  "version": 1,
  "goal": "Design the progressive tool exposure module",
  "category": "coding_assistant",
  "confidence": 0.92,
  "note": "The chat is about backend runtime design and tool exposure policy.",
  "active_tool_sets": ["default_core", "coding", "coding_write"],
  "last_updated_at": "2026-04-27T12:00:00Z",
  "source_tool": "start_note"
}
```

Recommended fields:

- `version`
  - internal-note schema version
- `goal`
  - current session goal
- `category`
  - backend-owned agent category
- `confidence`
  - agent confidence in the current goal and category
- `note`
  - short free-text summary of the current direction
- `active_tool_sets`
  - the currently activated tool set names
- `last_updated_at`
  - timestamp
- `source_tool`
  - `start_note`, `update_note`, or `triage`

Recommended rule:

- the runtime may still derive the session title from `goal`
- title is runtime-owned, not a field in the tool contract

## 6. Tool Metadata Model

The current `ToolDefinition` should be extended so tool exposure can be filtered by named sets.

Recommended extension:

```python
@dataclass(slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, object]
    requires_confirmation: bool = False
    tool_sets: list[str] = field(default_factory=list)
    is_internal_control: bool = False
```

Recommended meaning:

- `tool_sets`
  - bundle membership such as `default_core`, `coding`, `internet_access`
- `is_internal_control`
  - true for `start_note`, `update_note`, and `triage`

## 7. Tool Sets

### 7.1 Default Core

This set should always be active.

Recommended tools:

- `offer_options`
- `shell_command`
- `read_file`
- `triage`

### 7.2 Note Start

Visible only when the internal note is empty.

Recommended tools:

- `start_note`

### 7.3 Note Update

Visible only when the internal note already exists.

Recommended tools:

- `update_note`

### 7.4 Capability Sets

These are task-specific sets added by initial runtime triage or later triggered triage.

Examples:

- `coding`
- `coding_write`
- `internet_access`
- `research`
- `verification`

Recommended rule:

- `default_core` remains active
- the current activated capability sets remain active across later turns
- they are replaced only when a new `triage` decision is applied

## 8. `start_note` Contract

`start_note` is used when the internal note is empty.

Recommended input schema:

```json
{
  "type": "object",
  "properties": {
    "goal": { "type": "string" },
    "category": {
      "type": "string",
      "enum": [
        "general_assistant",
        "coding_assistant",
        "research_assistant",
        "task_execution_assistant"
      ]
    },
    "confidence": { "type": "number" },
    "note": { "type": "string" }
  },
  "required": ["goal", "category", "confidence", "note"]
}
```

Behavior:

1. validate `category`
2. persist the note
3. derive or refresh the session title from `goal`
4. update runtime context for later turns

Recommended result payload:

```json
{
  "accepted": true,
  "goal": "Design the progressive tool exposure module",
  "category": "coding_assistant",
  "confidence": 0.92,
  "note": "The chat is about backend runtime design and tool exposure policy."
}
```

## 9. `update_note` Contract

`update_note` is used when an internal note already exists.

The active agent is expected to compare the current context with the existing note and fill the tool arguments accordingly.

Recommended input schema:

```json
{
  "type": "object",
  "properties": {
    "goal": { "type": "string" },
    "category": {
      "type": "string",
      "enum": [
        "general_assistant",
        "coding_assistant",
        "research_assistant",
        "task_execution_assistant"
      ]
    },
    "confidence": { "type": "number" },
    "note": { "type": "string" }
  },
  "required": ["goal", "category", "confidence", "note"]
}
```

Behavior:

- compare the input with the stored internal note
- persist any updates to goal, category, confidence, or note
- update the runtime-injected internal note block for the next model call

Recommended rule:

- `update_note` does not manage tool set changes directly
- if the active agent needs a different agent profile or more tools, it should call `triage`

## 10. `triage` Contract

`triage` is the later re-triage trigger used by the active agent.

The payload is intentionally small.

Recommended input schema:

```json
{
  "type": "object",
  "properties": {
    "resaon_code": {
      "type": "string",
      "enum": [
        "missing_capability",
        "goal_changed",
        "category_mismatch",
        "tool_failure",
        "unsafe_to_continue"
      ]
    },
    "message": { "type": "string" }
  },
  "required": ["resaon_code", "message"]
}
```

Recommended behavior:

1. capture the triage request from the active agent
2. invoke the triage layer again
3. pass the current internal note, the active agent category, the active tool sets, the triage code, and the triage message into that triage layer
4. let the triage layer choose the next agent category and the minimal tool sets needed
5. persist the new active tool sets
6. continue the chat with the reassigned agent configuration

## 11. Initial Runtime Triage Vs Triggered Triage

### 11.1 Initial Runtime Triage

This is the existing first-turn flow.

Recommended behavior:

1. user starts a new chat
2. runtime triage selects the first agent category
3. runtime triage selects the initial capability sets
4. runtime activates those sets for the assigned agent
5. the agent later uses `start_note` to initialize the internal note

Initial runtime triage should not depend on `triage` tool output because no active agent has run yet.

### 11.2 Triggered Triage

This happens only after the active agent explicitly calls `triage`.

The triggered triage layer should receive:

- current `internal_note`
- current active agent category
- current active tool set names
- the `triage` payload: `resaon_code` and `message`
- the full list of available backend categories
- the full list of available tool set names

The triggered triage layer should return:

- the next agent category
- the minimal tool sets required for the new agent to continue
- an optional short triage note for logging or audit

Recommended rule:

- the triage layer chooses the full next active tool set list, not only a delta
- once persisted, that active set remains in effect until the next `triage`

## 12. Activated Tool Set Persistence

This is the key behavior for later turns.

When triggered triage expands the active tool sets, the expansion should persist.

Example:

1. the chat is currently assigned to `coding_assistant`
2. active tool sets are `default_core` and `coding`
3. the agent calls `triage` with message `need internet access`
4. triggered triage keeps the category as `coding_assistant`
5. triggered triage returns `default_core`, `coding`, and `internet_access`
6. the runtime persists those sets
7. later turns still expose `internet_access` until another `triage` changes the set

This means active tool exposure is stable across turns, not recalculated from scratch every time.

## 13. Runtime Components

### 13.1 `InternalNoteService`

Purpose:

- own the session internal-note record
- apply `start_note` and `update_note`
- keep note validation centralized

Recommended file:

- `src/aiix/runtime/internal_note.py`

Core responsibilities:

- create an empty internal note
- detect whether an internal note exists
- persist `start_note`
- persist `update_note`
- expose the current internal-note block to context assembly

### 13.2 `TriggeredTriageService`

Purpose:

- handle the re-triage flow caused by the `triage` tool
- keep it separate from the existing first-turn triage service

Recommended file:

- `src/aiix/runtime/triggered_triage.py`

Core responsibilities:

- accept the current internal note and triage request
- expose all category choices and all tool set names to the triage agent
- receive the next category and minimal tool sets
- persist the result back to session state

### 13.3 `ProgressiveToolExposureController`

Purpose:

- compute visible tools from persisted active tool sets
- substitute `start_note` with `update_note` after an internal note exists
- keep the visibility rules runtime-owned

Recommended file:

- `src/aiix/runtime/progressive_tool_exposure.py`

Core responsibilities:

- always include `default_core`
- include `note_start` when the internal note is empty
- include `note_update` when the internal note exists
- include all persisted active capability sets
- reject execution of tools outside the active set

### 13.4 `NoteToolExecutor`

Purpose:

- execute `start_note`, `update_note`, and `triage`

Recommended file:

- `src/aiix/runtime/note_tools.py`

Core responsibilities:

- validate payloads
- call `InternalNoteService`
- call `TriggeredTriageService` for `triage`
- return normalized results

## 14. Runtime Flow

### 14.1 New Chat

1. runtime performs initial runtime triage
2. runtime assigns the first agent category and initial active tool sets
3. runtime exposes `default_core` and `start_note` to that agent
4. agent calls `start_note`
5. runtime persists the internal note
6. later turns use `update_note`

### 14.2 Normal Turn

1. runtime loads the internal note and active tool sets
2. runtime exposes `default_core`, `update_note`, and the persisted capability sets
3. agent compares the current state with the internal note
4. agent calls `update_note` if the note should be refreshed
5. runtime continues the run with the same active tool sets

### 14.3 Re-Triage Turn

1. agent determines that the current category or tool sets are insufficient
2. agent calls `triage`
3. runtime invokes triggered triage with the current internal note and the triage payload
4. triggered triage selects the next category and full next active tool set list
5. runtime persists that decision
6. the next model call uses the reassigned agent context and the new active sets

## 15. ACE Integration

`AgenticContextEngineer` should inject the current internal note and active tool sets into the model context.

Recommended block:

```text
Current internal note:
- goal: Design the progressive tool exposure module
- category: coding_assistant
- confidence: 0.92
- note: The chat is about backend runtime design and tool exposure policy.

Current active tool sets:
- default_core
- coding
- coding_write

Control-tool rules:
- if the internal note is empty, call start_note
- if an internal note exists, compare with it and call update_note when needed
- if the current tools or category are not enough, call triage
```

This keeps the active agent aware of the current internal-note contract.

## 16. Integration With Existing Repo

### 16.1 Keep First-Turn Triage

Current state:

- `src/aiix/runtime/triage.py` handles first-turn category selection

Recommended change:

- keep this service for initial runtime triage
- do not replace it with `start_note`
- add a separate triggered-triage flow for later re-assignment

### 16.2 Extend `SessionRecord`

Recommended change:

- add `internal_note`
- add persisted `active_tool_sets` if that data should not live only inside `internal_note`

Recommended rule:

- either store `active_tool_sets` directly on the session record
- or store them inside `internal_note`
- but keep one clear source of truth

### 16.3 Extend `ToolRegistry`

Current state:

- `ToolRegistry.list_definitions()` returns every tool

Recommended change:

- store `tool_sets` on tool definitions
- add filtered listing by active tool set name
- reject calls to hidden tools even if they are globally registered

### 16.4 Update `AgentRuntime`

Before every model call:

1. load the persisted active tool sets
2. load the current internal note
3. ask `ProgressiveToolExposureController` for the visible tool definitions
4. inject the internal note into `ACE`
5. call the model with only the visible tools

After `start_note` or `update_note`:

- refresh the internal note block in context

After `triage`:

- refresh both the assigned category and the active tool sets
- continue the run with the new agent/tool exposure state

### 16.5 Bootstrap Wiring

Recommended additions:

- keep wiring `AgentTriageService` for initial runtime triage
- add `TriggeredTriageService`
- add `InternalNoteService`
- add `ProgressiveToolExposureController`
- register `start_note`, `update_note`, and `triage`

## 17. Suggested File Layout

Recommended additions:

```text
src/aiix/runtime/
  internal_note.py
  note_tools.py
  progressive_tool_exposure.py
  triggered_triage.py
```

Recommended touched files:

```text
src/aiix/runtime/agent.py
src/aiix/runtime/tool_registry.py
src/aiix/application/session_service.py
src/aiix/domain/models.py
src/aiix/bootstrap.py
```

## 18. Summary

The recommended `PTE` design is:

- keep the existing first-turn runtime triage layer
- use `start_note` to initialize a lightweight internal note
- use `update_note` to refresh that internal note on later turns
- use `triage` to trigger later re-assignment when the active agent needs a different category or more tools
- let triggered triage see the current internal note, the triage payload, and all tool set names
- persist the chosen active tool sets until the next `triage`

This gives `aiix` a stable internal-note layer plus a controlled way to expand tools only when the active agent proves it needs them.
