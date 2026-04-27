# Agentic Context Engineering: Memory System Design

## 1. Purpose

This document defines the memory-system design for `aiix` from the perspective of `Agentic Context Engineering` (`ACE`).

The goal is not just to store facts, but to make memory useful for the active agent at the right time, in the right amount, and with clear rules for how memory is created, selected, injected, updated, and forgotten.

In this design:

- the memory system is backend-owned
- `ACE` is the layer that decides how memory affects the model-facing context
- storage and retrieval stay separate from prompt assembly
- memory should improve continuity without making prompts noisy or unstable

## 2. Design Goals

- keep memory retrieval bounded and predictable
- separate conversation history from persistent memory
- support both session-local memory and cross-session user memory
- let `ACE` decide what memory to inject for the current request
- support gradual implementation from simple filesystem records to richer retrieval later
- avoid storing low-value or unsafe information by default

## 3. Core Principle

Memory is not the same thing as chat history.

Chat history is the ordered transcript of what happened.

Memory is a curated subset of durable information that may help future reasoning or execution.

`ACE` should treat memory as structured context candidates, not as raw transcript replay.

## 4. Memory Layers

The system should use layered memory with different rules for each layer.

### 4.1 Working Context

This is not persisted as memory.

It includes:

- the current request
- recent conversation turns
- tool results relevant to the current turn
- runtime heads-up context
- instruction chain selected for the session

This is owned by `ACE` and rebuilt for each model call.

### 4.2 Session Memory

This is durable memory scoped to one session/topic.

Examples:

- current project goals
- temporary user preferences for this topic
- session-specific decisions
- unresolved follow-up items
- rolling session summary

Rules:

- default memory scope for new learned facts
- should not automatically leak into other sessions
- may later be promoted into long-term memory through explicit backend logic

### 4.3 User Profile Memory

This is durable memory shared across sessions for the local user.

Examples:

- tone preferences
- preferred coding style
- preferred output formatting
- default tools or workflows
- stable constraints

Rules:

- should be more conservative than session memory
- should contain stable preferences, not one-off conversation facts

### 4.4 Long-Term Agent Memory

This is durable cross-session memory for reusable facts learned from prior work.

Examples:

- recurring project conventions
- stable environment facts that remain useful over time
- reusable task patterns or known project constraints

Rules:

- should require stronger confidence than session memory
- should be reviewed by backend rules before promotion

## 5. High-Level Architecture

```mermaid
flowchart TD
    A["User message / tool result / session state"] --> B["ACE Context Planner"]
    B --> C["Memory Query Builder"]
    C --> D["Memory Retriever"]
    D --> E["Memory Ranker"]
    E --> F["Context Assembler"]
    F --> G["Model-facing prompt/messages"]

    H["Conversation + model response + tool results"] --> I["Memory Extractor"]
    I --> J["Memory Candidate Evaluator"]
    J --> K["Memory Upsert / Promote / Ignore"]
    K --> L["Memory Store"]
    L --> D
```

## 6. Main Components

### 6.1 Memory Query Builder

Purpose:

- derive retrieval intent from the active request and session state

Inputs:

- current user message
- session category / agent profile
- recent conversation
- current task state

Output:

- one or more structured memory queries

Example query intent:

- retrieve session-specific project goals
- retrieve user formatting preferences
- retrieve unresolved items from this session

### 6.2 Memory Retriever

Purpose:

- fetch candidate memory records from storage

Expected support:

- session scope lookup
- user scope lookup
- future long-term scope lookup
- filter by kind, tags, recency, or source

### 6.3 Memory Ranker

Purpose:

- decide which memory candidates are actually relevant enough to inject

Ranking signals:

- scope match
- explicit topic match
- recency
- stability
- confidence
- future semantic similarity

Output:

- a small ranked list of memory records for this turn

### 6.4 Context Assembler

Purpose:

- convert selected memory into model-facing context blocks

Rules:

- memory should be summarized into compact context
- memory should not be dumped as raw database rows
- memory blocks should be ordered after instructions and runtime heads-up, but before or alongside selected conversation history

### 6.5 Memory Extractor

Purpose:

- inspect conversation outcomes and identify possible durable memories

Extraction sources:

- user statements
- assistant conclusions
- tool outputs
- explicit user corrections

Candidate types:

- preference
- fact
- session goal
- unresolved task
- summary

### 6.6 Memory Candidate Evaluator

Purpose:

- decide whether to persist, merge, ignore, or promote a candidate

Evaluation questions:

- is this stable enough to remember?
- is it specific to the current session?
- is it just transient chat noise?
- does it conflict with an existing memory?
- is it safe to store?

### 6.7 Memory Upsert / Promotion Logic

Purpose:

- merge repeated facts instead of duplicating them
- revise stale memory when better information appears
- promote session memory into long-term memory only by explicit backend logic

## 7. Memory Record Design

The current domain model already has a simple `MemoryRecord`. The memory system should evolve around that simple shape first, then add richer metadata later if needed.

Recommended logical fields:

- `memory_id`
  - stable ID for one memory record
- `scope`
  - `session`, `user`, or future `long_term`
- `session_id`
  - required when scope is `session`
- `content`
  - normalized remembered content
- `updated_at`
  - last revision time

Recommended future metadata:

- `kind`
  - `preference`, `fact`, `goal`, `summary`, `task_state`
- `confidence`
  - estimated durability / trust
- `source`
  - `user`, `assistant`, `tool`, `derived`
- `tags`
  - retrieval hints

Initial rule:

- keep stored records simple
- let `ACE` own selection and formatting logic

## 8. Read Path In ACE

On each important model call, `ACE` should follow this flow:

1. inspect the active request and current session state
2. decide whether memory is needed for this turn
3. build a query for session memory and user memory
4. retrieve candidate records
5. rank and filter them
6. inject only the top useful records into the context

Important rule:

- do not inject memory automatically on every turn if it adds no value

Memory should be optional, targeted, and bounded.

## 9. Write Path After A Turn

After a user message, assistant response, or tool result, the system should optionally try to write memory.

Suggested flow:

1. collect candidate memory statements
2. classify each candidate as session-only, user-profile, long-term, or ignore
3. deduplicate against existing relevant memory
4. upsert or revise the chosen memory record
5. update timestamps and confidence

Examples of things worth storing:

- “Use markdown tables by default”
- “This session is about the aiix backend architecture”
- “The user prefers concise technical answers”

Examples of things not worth storing:

- one-off greetings
- transient command output
- low-confidence guesses
- raw secrets

## 10. Session Summary Memory

The system should support a rolling session summary.

Purpose:

- compress long session history into a reusable memory block
- reduce prompt size for older sessions
- preserve goals, decisions, and unresolved items

Recommended behavior:

- update the summary periodically instead of every turn
- store it as session-scoped memory
- treat it as a high-priority retrieval candidate for long sessions

### 10.1 Session Goal Memory And Confirmation

The system should not assume that every session starts with a clear goal.

A session goal may begin as:

- missing
- vague
- implied only through several turns

The memory system should allow `no goal yet` as a valid state.

### 10.2 Goal Extraction

The backend should infer a possible session goal only when enough evidence appears.

Signals:

- the user states a goal directly
- several turns point to the same task or topic
- the session accumulates a stable working direction
- a clarification answer makes the intent concrete

### 10.3 Goal Confirmation Pattern

When the backend has enough confidence in a likely session goal, it should not immediately store it as confirmed memory.

Instead, it should create a provisional goal candidate and ask the user to confirm it.

Example:

- `It sounds like your goal for this session is to design the ACE memory system. Should I treat that as the main goal?`

Recommended flow:

1. backend detects a likely session goal
2. backend creates a provisional goal candidate
3. agent asks the user to confirm or correct it
4. if the user confirms, the goal is stored as confirmed session memory
5. if the user edits it, the revised goal is stored
6. if the user rejects or ignores it, the session continues without a confirmed goal

### 10.4 Goal States

Suggested lifecycle states:

- `unset`
- `proposed`
- `confirmed`
- `rejected`
- `revised`

This allows the backend to distinguish:

- no known goal
- a likely but unconfirmed goal
- a stable confirmed goal
- a goal that was corrected by the user

### 10.5 Design Rules

- do not force a goal too early
- do not fabricate a goal from weak evidence
- prefer user confirmation before durable storage
- allow goal revision when session intent becomes clearer
- keep at most one pending goal confirmation at a time

### 10.6 Retrieval Behavior

If no confirmed goal exists:

- rely on recent chat context
- use session summary when available
- do not inject a fabricated goal into the model context

If a goal is confirmed:

- treat it as high-priority session memory
- inject it when it helps task continuity and planning

## 11. Relevance Rules

Memory injection should prefer:

- current-session memory over global memory
- explicit user preferences over inferred preferences
- newer facts over stale ones
- compact summaries over many redundant records

Memory injection should avoid:

- contradictory records without reconciliation
- low-confidence speculative facts
- overly verbose memory blocks
- repeated injection of the same content every turn

## 12. Safety And Privacy

Never store the following as memory:

- API keys
- access tokens
- passwords
- secret environment values
- raw credentials from tool output

Be careful with:

- filesystem paths that may be sensitive
- personally identifying information
- tool output that contains secrets or internal tokens

Recommended rule:

- memory write should pass through a sanitization step before persistence

## 13. Storage Strategy

The memory system should use the existing pluggable storage design.

For the first implementation:

- use filesystem-backed `MemoryRepository`
- keep retrieval simple and metadata-light
- use direct filtering by scope and basic string matching

Later enhancements:

- add vector or semantic retrieval
- add richer ranking
- add memory decay / archival rules
- add explicit promotion workflows

## 14. Suggested Implementation Phases

### Phase 1: Minimal Useful Memory

- session memory only
- user profile memory only
- manual / heuristic extraction
- direct retrieval by scope
- inject as compact text blocks through `ACE`

### Phase 2: Better Selection

- add memory kinds
- add confidence and source
- add rolling session summary
- add deduplication and merge rules

### Phase 3: Advanced Retrieval

- semantic retrieval
- promotion from session to long-term memory
- memory decay / archival
- richer conflict resolution

## 15. ACE Integration Rule

Memory should not talk directly to the model gateway.

Instead:

- memory storage owns persistence
- memory retrieval owns candidate lookup
- `ACE` decides whether memory is used for this request
- `ACE` formats retrieved memory into the final context

This keeps:

- memory reusable
- prompt logic centralized
- provider adapters simple

## 16. Initial Recommendation For This Repo

For `aiix`, the best first implementation is:

- session memory
- user profile memory
- rolling session summary
- no vector store yet
- no automatic long-term promotion yet
- `ACE`-owned retrieval and bounded injection

That gives the backend a practical memory system without overbuilding the first version.

## 17. Memory Retrieval Strategy

The recommended retrieval strategy is:

- retrieve less
- retrieve the right things
- keep memory injection bounded

### 17.1 Retrieval Order

Memory retrieval should check scope in this order:

1. current `session` memory
2. `user profile` memory
3. future `long-term` memory

This keeps the current topic dominant and reduces cross-session noise.

Retrieval by scope should also be configurable.

Recommended switches:

- `enable_session_memory`
- `enable_user_profile_memory`
- `enable_long_term_memory`

At minimum, the system should support turning `user profile` memory and `long-term` memory on or off independently.

Recommended default:

- session memory: on
- user profile memory: on
- long-term memory: off until the feature is implemented and stable

### 17.2 Retrieval Intent

`ACE` should derive retrieval intent from:

- current user request
- agent category / selected profile
- recent conversation turns
- current run state
- tool results when relevant

The retrieval intent should identify what type of memory is needed, such as:

- preference
- project goal
- prior decision
- unresolved task
- environment fact
- session summary

Memory should be retrieved because the current turn needs it, not because memory exists.

### 17.3 Cheap Filters First

The first implementation should avoid expensive retrieval logic.

Start with simple filters:

- scope match
- session ID
- memory kind
- tags
- recency
- confidence
- direct keyword overlap

This keeps retrieval fast, explainable, and easy to debug.

### 17.4 Ranking Strategy

After filtering, rank candidates by:

- scope priority
- topical match
- recency
- stability
- confidence
- direct usefulness to the current request

Recommended default behavior:

- session memory should usually outrank global memory
- explicit user preferences should outrank inferred ones
- concise summaries should outrank many redundant records

### 17.5 Injection Budget

Do not inject every retrieved memory into the model context.

Use a small bounded set, for example:

- one rolling session summary
- two to five top relevant memory records
- zero to two user preference records

This keeps prompts compact and avoids repeated memory noise.

### 17.6 Memory Formatting

Retrieved memory should be converted into compact context blocks, not inserted as raw storage records.

Examples:

- `User preference: prefers concise technical answers.`
- `Session goal: design the aiix backend architecture.`
- `Prior decision: use stdio transport for the prototype.`

Formatting is owned by `ACE`, not by the storage layer.

### 17.7 Re-check On Important Turns

Memory retrieval should be re-evaluated on important inference steps, especially after:

- a user clarification
- a tool result
- a triage decision
- a session-state update

Relevant memory may change during the same run, so retrieval should not be treated as a one-time load.

### 17.8 Future Evolution

The first implementation should use:

- scope-based lookup
- simple filtering
- lightweight ranking

Later improvements may add:

- semantic retrieval
- vector search
- stronger deduplication
- memory decay / archival
- promotion from session memory to long-term memory

In short:

- retrieve by scope
- filter by intent
- rank by relevance
- inject only a few high-value memories
