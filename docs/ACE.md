# Agentic Context Engineering Design

## Implemented prompt assembly

For the executable architecture see [AIIX](aiix.md) and [memory](memory.md).
The sections below preserve the original design proposal. The current ACE
uses the selected memory module's prompt parts and per-input notes. It does
not run model calls while rendering context. A child receives its role,
report contract, eligible frozen context, and only the guidance referenced
by its advertised tools. ACE deduplicates fragments in advertisement order.

## 1. Purpose

This document defines the design of `Agentic Context Engineering` (`ACE`) for `aiix`.

The goal is not just to store facts, but to make the full model-facing context useful for the active agent at the right time, in the right amount, and with clear rules for how session metadata, instructions, memory, and runtime context are created, selected, injected, updated, and revised.

In this design:

- the memory system is backend-owned
- session metadata is the primary control sheet for one session
- `ACE` is the layer that decides how memory affects the model-facing context
- `ACE` also decides how session metadata, instructions, tool permissions, and clarification state affect the model-facing context
- storage and retrieval stay separate from prompt assembly
- memory should improve continuity without making prompts noisy or unstable

## 2. Design Goals

- keep memory retrieval bounded and predictable
- keep session metadata explicit, inspectable, and revisable
- separate conversation history from persistent memory
- support both session-local memory and cross-session user memory
- let `ACE` decide what memory to inject for the current request
- let `ACE` manage the session instruction stack, allowed tool set, and clarification flow through explicit metadata
- support gradual implementation from simple filesystem records to richer retrieval later
- avoid storing low-value or unsafe information by default

## 3. Core Principle

Session metadata is not the same thing as chat history.

Session metadata is the backend-owned working sheet that captures what the agent currently believes about the session, such as the title, goal, allowed tools, active instruction profile, known user preferences, and related memory topics.

Chat history is the ordered transcript of what happened.

Memory is a curated subset of durable information that may help future reasoning or execution.

`ACE` should treat session metadata and memory as structured context candidates, not as raw transcript replay.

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
    M["Session Metadata"] --> B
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
    J --> M
    M --> F
```

## 6. Main Components

### 6.1 Memory Query Builder

Purpose:

- derive retrieval intent from the active request, session state, and session metadata

Inputs:

- current user message
- current session metadata
- selected agent working area
- recent conversation
- current task state

Output:

- one or more structured memory queries

Example query intent:

- retrieve memories related to the current goal in session metadata
- retrieve user preferences that match current session preferences
- retrieve unresolved items related to the current metadata topics

### 6.2 Memory Retriever

Purpose:

- fetch candidate memory records from storage

Expected support:

- session scope lookup
- user scope lookup
- future long-term scope lookup
- filter by metadata-derived topics, kind, tags, recency, or source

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
- memory blocks should be ordered after instructions, runtime heads-up, and compact session metadata projection, but before or alongside selected conversation history

### 6.5 Memory Extractor

Purpose:

- inspect conversation outcomes and identify possible durable memories

Extraction sources:

- user statements
- assistant conclusions
- tool outputs
- explicit user corrections
- session metadata updates and confirmed clarifications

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

1. inspect the active request, current session state, and stored session metadata
2. use the metadata to determine whether memory is needed for this turn
3. derive retrieval hints from metadata such as:
   - current goal
   - session preferences
   - related memory topics
   - selected agent working area
4. build a query for session memory and user memory from those hints
5. retrieve candidate records
6. rank and filter them against the active metadata
7. inject only the top useful records into the context

Important rule:

- do not inject memory automatically on every turn if it adds no value
- do not retrieve memory independently of session metadata unless the runtime has a strong reason

Memory should be optional, targeted, and bounded.

## 9. Write Path After A Turn

After a user message, assistant response, or tool result, the system should optionally try to write memory.

Suggested flow:

1. collect candidate memory statements
2. compare them with the current session metadata
3. classify each candidate as:
   - already represented in metadata only
   - worth persisting as session memory
   - worth persisting as user-profile memory
   - worth ignoring
4. deduplicate against existing relevant memory
5. upsert or revise the chosen memory record
6. update metadata hints such as goal, preferences, or related memory topics when needed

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
- rely on session metadata if it contains a provisional goal or related topic hints
- use session summary when available
- do not inject a fabricated goal into the model context

If a goal is confirmed:

- treat it as high-priority session memory
- mirror it in session metadata as the active goal
- inject it when it helps task continuity and planning

## 11. Relevance Rules

Memory injection should prefer:

- memories that match the current session metadata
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
- use direct filtering by scope, session metadata topics, and basic string matching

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
- session metadata provides the main retrieval hints and current working intent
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
- let session metadata drive what "the right things" means for this turn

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
- current session metadata
- selected agent working area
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

Memory should be retrieved because the current turn and current session metadata need it, not because memory exists.

### 17.3 Cheap Filters First

The first implementation should avoid expensive retrieval logic.

Start with simple filters:

- scope match
- session ID
- memory kind
- tags
- recency
- confidence
- current goal from session metadata
- session preferences from session metadata
- related memory topics from session metadata
- direct keyword overlap

This keeps retrieval fast, explainable, and easy to debug.

### 17.4 Ranking Strategy

After filtering, rank candidates by:

- scope priority
- topical match
- match to current session metadata
- recency
- stability
- confidence
- direct usefulness to the current request

Recommended default behavior:

- session memory should usually outrank global memory
- explicit user preferences should outrank inferred ones
- memories that match `related_memory_topics` should outrank generic memories
- concise summaries should outrank many redundant records

### 17.5 Injection Budget

Do not inject every retrieved memory into the model context.

Use a small bounded set, for example:

- one rolling session summary
- two to five top relevant memory records
- zero to two user preference records

This keeps prompts compact and avoids repeated memory noise.

The budget should be applied after metadata matching, so the context is filled with the most metadata-relevant items first.

### 17.6 Memory Formatting

Retrieved memory should be converted into compact context blocks, not inserted as raw storage records.

Examples:

- `User preference: prefers concise technical answers.`
- `Session goal: design the aiix backend architecture.`
- `Prior decision: use stdio transport for the prototype.`

Formatting is owned by `ACE`, not by the storage layer.

ACE should also keep the memory block aligned with session metadata, so injected memory reinforces the active goal, preferences, and retrieval topics instead of drifting away from them.

### 17.7 Re-check On Important Turns

Memory retrieval should be re-evaluated on important inference steps, especially after:

- a user clarification
- a tool result
- a triage decision
- a session-state update
- a metadata update
- a confirmed answer from `ask_question`
- a tool-set or capability change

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

## 18. Session Metadata-Centered ACE

The next ACE design step is to make `session metadata` the main control sheet for each session.

Instead of treating context assembly as only:

- instructions
- recent chat history
- memory retrieval

ACE should assemble context from a durable session metadata record that captures the agent's current understanding of the session.

### 18.1 Purpose

Session metadata should let ACE:

- keep a stable working title for the chat
- track the session goal and how confident the backend is about it
- remember active user preferences relevant to this session
- control the minimum allowed tool set for the session
- track which memory topics should be retrieved
- carry pending clarifications or open questions forward
- project the most important session facts back into the next model-facing context

This makes ACE more explicit, inspectable, and easier to revise over time.

### 18.2 Core Rule

For each session:

- chat history records what happened
- memory stores durable facts
- session metadata stores the current working understanding that ACE should use to steer the next turn

Session metadata is not a replacement for memory.

It is the runtime-owned context sheet that connects:

- triage
- prompt selection
- tool registration
- memory retrieval
- user clarification
- future metadata drift correction

### 18.3 Suggested Session Metadata Shape

The first version should stay simple.

Recommended logical fields:

- `title`
  - current chat title
- `goal`
  - short summary of the current session goal
- `goal_confidence`
  - confidence that the goal is correct
- `agent_area`
  - selected working direction for this session
- `prompt_recipe`
  - area, behavior, and tool-instruction assets resolved by ACE
- `allowed_tool_sets`
  - allowed tool sets currently active for this session
- `tool_set_state`
  - per-tool-set lifecycle and usage statistics for this session
- `session_preferences`
  - session-scoped preferences that affect behavior or formatting
- `related_memory_topics`
  - keywords or topics that ACE should use as memory retrieval hints
- `open_questions`
  - pending clarifications that still need user input
- `updated_at`
  - last metadata revision time

Initial rule:

- keep the metadata human-readable
- keep fields compact
- keep list fields short
- favor short normalized text over raw transcript fragments

### 18.4 Metadata As The ACE Input Sheet

Before each important model call, ACE should use the session metadata sheet to decide:

- which instruction chain should be active
- which tool sets should be exposed to the model
- whether user clarification is still pending
- which memory topics are worth retrieving
- which metadata facts should be projected into the model-facing context

The metadata sheet should therefore be treated as a first-class ACE input, not just as storage.

### 18.5 `create_session_metadata`

The first triage inference for a new session should use a default ACE function called `create_session_metadata`.

Purpose:

- create the first structured metadata sheet for a new chat
- let the agent fill a backend-defined information form instead of only returning free text

This function should be model-callable by default.

Recommended fields for the function payload:

- `title`
  - proposed session title
- `goal`
  - proposed main goal
- `goal_confidence`
  - confidence for the goal
- `agent_area`
  - best-fit name from the candidate working-area list
- `prompt_recipe`
  - area, behavior, and tool-instruction assets to activate
- `allowed_tool_sets`
  - minimal tool sets needed for the session right now
- `related_memory_topics`
  - topics ACE should use later for retrieval
- `session_preferences`
  - session-scoped preferences already visible from the first user message

Rules:

- this function is for metadata creation, not for answering the user
- it should run during the first session triage pass
- the backend should validate and persist the returned metadata
- after persistence, the backend should rebuild the agentic context from that metadata and then continue with the original user request

### 18.6 `update_metadata`

Each later conversation turn should allow the agent to call `update_metadata`.

Purpose:

- keep the session metadata aligned with the user's current intention
- correct drift when the topic, goal, needed tools, or preferences change

This function should also be model-callable by default.

Recommended payload shape:

- `title`
  - optional updated title
- `goal`
  - optional revised goal
- `goal_confidence`
  - optional revised confidence
- `agent_area`
  - optional replacement working direction
- `allowed_tool_sets`
  - optional revised minimal tool sets
- `related_memory_topics`
  - optional revised retrieval topics
- `session_preferences`
  - optional preference additions or corrections
- `open_questions`
  - optional pending clarifications

Rules:

- `update_metadata` is an information-sheet update, not a task tool
- the agent should call it only when the metadata needs alignment
- the backend should merge provided updates into the stored session metadata
- the updated metadata should be used for the next model call in the same run when possible

### 18.7 Metadata Drift Evaluation

When session metadata is injected into the context, the agent should evaluate whether the metadata still fits the conversation.

Common drift cases:

- the user changed the task goal
- the current title no longer matches the session
- the current allowed tool sets are no longer enough
- the session preferences were corrected by the user
- the memory retrieval topics are now different

Recommended rule:

- if the drift is clear, call `update_metadata`
- if the drift is ambiguous, call `ask_question`

### 18.8 `ask_question`

The default ACE tool set should include `ask_question`.

Purpose:

- let the agent explicitly ask the user to confirm or correct uncertain metadata
- let the agent present candidate options instead of forcing a guessed conclusion

Recommended payload:

- `question`
  - the question to show the user
- `options`
  - a short list of candidate answers
- `allow_free_text`
  - whether the user can type something else
- `target_fields`
  - which metadata fields the answer is expected to clarify

Behavior:

- the backend should pause the run and surface the question to the UI
- the UI should let the user pick an option or enter custom text
- the user's confirmation should be treated as `100% confidence` information for the targeted fields
- after the user responds, the backend should resume the run and let the agent continue with the clarified metadata

This tool should be the preferred path when the agent has a high-value guess but should not silently lock it in.

### 18.9 `request_capability`

The default ACE tool set should include `request_capability`.

Purpose:

- let the agent tell the runtime that the currently allowed tool sets are insufficient
- request a new capability or tool set explicitly, with a reason

Example:

- if internet access is not currently available and the user asks the agent to inspect a URL, the agent should call `request_capability` instead of pretending it can solve the request with the existing tool set

Recommended payload:

- `requested_capabilities`
  - one or more desired capabilities or tool sets
- `reason`
  - why they are needed

Behavior:

- this is a request to the runtime, not direct tool execution
- the runtime may approve, deny, or defer the request
- if approved, the runtime should update the session metadata and allowed tool sets
- the agent should then continue with the same task using the expanded context

### 18.9.1 Tool Sets As The Allowed Unit

The allowed capability unit should be a `tool set`, not one individual tool.

This means:

- ACE and the runtime should register tools in grouped sets
- session metadata should track allowed tool sets
- requesting one capability may add multiple tools at once if they belong to the same set

Example:

- requesting an `internet_access` tool set may add all internet-related tools in that set to the allowed list for the session

Design rule:

- the agent should reason about capabilities at the tool-set level
- the runtime may still expose individual tool schemas to the model, but tool permission and lifecycle should be managed by tool set

### 18.9.2 Tool Set Statistics

Each session should keep a small statistics record for every tool set that becomes active in that session.

Recommended statistics fields:

- `tool_set_name`
  - stable tool set identifier
- `call_count`
  - total number of calls to any tool inside the set during the session
- `called_turns`
  - list or count of turns where the set was used
- `average_call_cycle`
  - average number of conversation turns between uses
- `call_cycle_variance`
  - variance of the calling cycle
- `lifecycle`
  - current remaining lifecycle value for this session
- `default_lifecycle`
  - configured lifecycle used when the set is activated or reset

Purpose:

- estimate how often a tool set is used in practice
- support later lifecycle tuning
- give the backend evidence for keeping or removing temporary capability sets

The first implementation can keep these records simple and session-scoped.

### 18.9.3 Tool Set Lifecycle

Non-default tool sets should have a lifecycle in each session.

Rules:

- default ACE coordination tools remain always available
- default task tool sets chosen at session creation may remain always available if defined that way by policy
- non-default tool sets added later should start with a predefined lifecycle value
- the lifecycle value is configured ahead of time and is not calculated during the live run

Turn-based behavior:

1. when a non-default tool set is added to the session, initialize its lifecycle
2. for each conversation turn where no tool in that set is called, decrease lifecycle by `1`
3. if any tool in the set is called during a turn:
   - reset lifecycle to the predefined lifecycle value
   - update the tool set statistics
4. when lifecycle reaches `0`, remove the tool set from the allowed list for the session

This gives temporary capability expansion a natural expiration model.

### 18.9.4 Tool Set Lifecycle And Metadata

The session metadata should be able to reflect:

- which tool sets are currently allowed
- which ones are default
- which ones are temporarily added
- the current lifecycle state of temporary tool sets

Recommended rule:

- the full statistics object can stay in backend metadata or storage
- the model-facing context should only receive the compact parts it needs, such as the currently allowed tool sets

### 18.9.5 Tool Set Reporting Utility

The backend should provide a utility script that loops through tool-set statistics and generates a report for each tool set.

The report should summarize:

- tool set name
- total call count
- average call cycle
- call cycle variance
- current configured lifecycle
- recommended lifecycle based on observed usage

Suggested usage:

1. collect tool-set statistics from sessions
2. generate a report for review
3. once confirmed, update the configured lifecycle for each tool set

Lifecycle update rule:

- the reporting utility should propose:
  - `new_lifecycle = average_call_cycle + call_cycle_variance`
- the update should happen only after confirmation, not automatically during normal runtime

This keeps runtime behavior stable while still allowing lifecycle tuning from real usage data.

### 18.10 Default ACE Coordination Tool Set

The following functions should be allowed by default for agent coordination:

- `create_session_metadata`
- `update_metadata`
- `ask_question`
- `request_capability`

These are ACE coordination tools.

They are different from task tools such as:

- `shell_command`
- future browser, web, or file tools

Design rule:

- ACE coordination tools should always be available by default
- task tools should be filtered by the current session metadata and runtime policy
- non-default task tools should normally be managed through tool sets

### 18.11 Context Projection From Metadata

ACE should not dump the full metadata record into every model call.

Instead, ACE should project the most important fields into a compact context block, for example:

- current title
- current goal and confidence
- selected agent working area
- important session preferences
- current allowed tool sets
- related memory topics
- pending open questions if any

Recommended rule:

- project the metadata as compact structured context
- keep the stored metadata richer than the injected context block
- include only what helps the current turn

### 18.12 First-Turn Flow

Recommended first-turn ACE flow:

1. create a provisional session
2. run a first triage inference with the default ACE coordination tools available
3. agent calls `create_session_metadata`
4. backend validates and stores the metadata
5. backend updates title, agent area, prompt recipe, and allowed tool sets
6. ACE rebuilds the model-facing context from the stored metadata
7. backend replays the same initial user message as the first real task turn

Important rule:

- the first metadata creation pass should shape the session before the first main answer is produced

### 18.13 Ongoing Turn Flow

Recommended later-turn ACE flow:

1. load stored session metadata
2. assemble context from instructions, metadata projection, chat history, and selected memory
3. call the model
4. if the model sees drift, it may call `update_metadata`
5. if the model is uncertain, it may call `ask_question`
6. if the model lacks tools, it may call `request_capability`
7. backend updates metadata and rebuilds context as needed
8. continue until the run can complete

### 18.14 Relationship To Memory

Session metadata and memory should work together, but they have different jobs.

Recommended distinction:

- session metadata stores the current working sheet for the session
- memory stores durable facts that may help future reasoning

Examples:

- `current goal` belongs in session metadata first
- `confirmed goal` may also be written into session memory
- `related_memory_topics` belongs in session metadata
- retrieved memory snippets belong in the injected context, not back into metadata unless they change the working understanding

### 18.15 Minimal First Implementation

The first implementation can stay simple.

Recommended first step:

- add persistent session metadata storage
- add the four default ACE coordination functions
- use `create_session_metadata` on first turn
- allow `update_metadata` on later turns
- wire `ask_question` to the existing interaction flow
- wire `request_capability` to tool-set expansion
- track simple per-session tool-set statistics
- provide a reporting utility for lifecycle review
- project a compact metadata block into the system/context prompt

This gives ACE a strong control structure before more advanced memory and retrieval logic is added.
