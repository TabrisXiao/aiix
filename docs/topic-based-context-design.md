# Topic-Based Context Management for Agents — Design Document

## 1. Problem Statement

Current agent platforms expose the **entire conversation history** to the LLM on every inference. This has several drawbacks:

- Context bloat: thousands of conversations get fed to the model even when most are irrelevant to the current task.
- Diluted focus: the model’s attention is spread across unrelated topics, weakening its reasoning on the topic the user actually cares about.
- Poor scalability: as history grows, context windows fill up and compression becomes ad hoc and lossy.

**Core insight:** A user’s history typically clusters into a modest number of largely self-contained topics (e.g., ~12 topics across thousands of messages). When working on one topic, the agent rarely needs the others. Exposing only topic-relevant context — with the rest folded into short abstracts that can be expanded on demand — should improve focus, coherence, and efficiency.

-----

## 2. Core Concept

Instead of a flat conversation log, context is organized as a **directed graph of topics**:

- Each **node** = one topic/task, containing its conversation history plus a structured summary.
- Each **edge** = a weighted relationship between topics (e.g., “subtask of”, “related to”).
- On each inference, the agent sees:
1. The **active topic’s** full conversation (in the message thread), and
1. A **compact index of other topics** (ID + abstract) injected into the prompt, retrievable on demand via a tool.

The agent navigates this graph like moving between nodes: work on A → pivot to subtask B → finish B → return to A with B’s results injected as a summary.

-----

## 3. Topic Node Structure

When a topic is closed (folded), the agent generates a summary with **three sections**:

1. **Topic content / goal** — what the topic is about and what the user wants to achieve.
1. **Approach / roadmap** — what has been done and what has been tried.
1. **Results** — the outcomes and conclusions reached.

Each node also carries:

- **Unique ID** — used by the retrieval tool to expand the topic.
- **Metadata** (intrinsic node properties):
  - Completion status (done / in progress)
  - Revisit count and a **weighted reference score** (see §7)
  - Key extractable points (candidate long-term memories, user behaviors/preferences)
  - Usage tracking: what triggered each retrieval and what was actually used from it
  - Exclusion tags for rejected directions (brief note on *why* it was rejected, so the full node can be safely pruned later without losing the lesson)

**Design rule:** metadata holds properties intrinsic to a node; **relationships live on edges**, not in metadata.

-----

## 4. Edge Structure

- Edges are **directed and weighted**, representing relationship type and strength (e.g., “B is a subtask of A, strength 0.7”).
- A **graph** (not a tree) is used because a subtask may relate to multiple parent topics.
- Edges are built **dynamically** as a side effect of classification (§5): when the agent classifies an incoming message, it also outputs relatedness judgments (“new topic, related to A with strength 0.7”), which create or strengthen edges.
- Repeated meaningful linking strengthens an edge; unused weak edges are candidates for pruning.

-----

## 5. Two-Stage Inference Pipeline

Every incoming user message triggers **two inference passes**:

### Stage 1 — Classification

Performed by the **main LLM with a tailored prompt** (no custom model needed initially). It decides one of:

- **Continuation** of the current topic.
- **Pivot to a new topic** → close the current topic: generate the three-part summary, assign an ID, store the node. Output includes relatedness to existing topics (edge creation).
- **Return to a previous topic** → search the graph/notes for the best-fit node and unfold it.

The classifier is given tools/choices for these actions so the decision is explicit and structured.

### Stage 2 — Response Generation

Based on the classification:

- Retrieve the relevant topic’s conversation and inject it into the message thread.
- Fold all other topics into the prompt as an **indexed list of abstracts** (ID + short summary).
- Run the actual response inference.

### Returning to a topic (unfold)

When the user returns to topic A after finishing subtask B:

- A’s conversation history is re-expanded into the thread.
- B’s **summary (including results)** is inserted into the prompt so the agent knows B happened and what came of it — without B’s full history.

-----

## 6. Handling Misclassification (Cheap Rollback)

The agent’s classification is **trusted by default** — it does not ask the user to confirm every judgment (that would break conversational flow). Instead:

- When the agent detects a pivot, it **narrates its judgment naturally** (“It sounds like we’re moving in a new direction…” / “This seems related to project A, so I’ll continue from there”), giving the user a lightweight chance to object.
- If the user corrects it (“no, this is actually about project A”), rollback is cheap:
1. Delete the mistakenly created node.
1. Fold any useful content from it back into the correct parent node.
1. Reconstruct the context for the correct topic and continue.
- The graph structure makes this clean — no orphaned branches, no lost information.

-----

## 7. Importance Scoring & Edge Weighting

### Why raw frequency is not enough

A topic mentioned repeatedly as a **throwaway reference** should not score as important. Importance must weight *why* a topic was referenced, not just *how often*.

### Signals for edge weight / relatedness (combined as a weighted sum)

|Signal                                             |How it’s computed                                                                                            |Notes                                         |
|---------------------------------------------------|-------------------------------------------------------------------------------------------------------------|----------------------------------------------|
|**Explicit user statements**                       |Tailored prompt extracts statements like “this relates to project A”                                         |Strong, clean signal — weight heavily         |
|**Functional dependency**                          |Tailored prompt judges whether solving B unblocks/contributes to A; track whether B’s outputs get reused in A|Strong signal, interpretable                  |
|**Semantic similarity**                            |Embed topic summaries, measure vector distance                                                               |Baseline signal; noisier — include but monitor|
|*(optional)* Temporal proximity, vocabulary overlap|Heuristics                                                                                                   |Low weight; noisy                             |

Starting approach: implement explicit signals + functional dependency via tailored prompts, add embedding similarity as a baseline, combine with tunable weights (e.g., 40/30/20/10 as a starting point), then adjust based on observed outcomes.

### Usage-aware importance (for nodes)

When the agent retrieves a topic, **log the trigger and what was actually used** from the retrieved context. Over time this distinguishes topics that drive decisions from topics that merely get name-dropped. This feeds:

- **Context compression decisions** — when context must be compressed, keep high-importance nodes (even completed ones that keep getting meaningfully referenced) and prune low-impact ones.
- **Memory extraction** — metadata flags *candidate* long-term memories (user behaviors, preferences); these are validated (by agent or user) before promotion into the memory system, rather than auto-committed.

-----

## 8. Tools Exposed to the Agent

|Tool                            |Purpose                                                                            |
|--------------------------------|-----------------------------------------------------------------------------------|
|`expand_topic(id)`              |Retrieve full context of a folded topic when the agent judges it necessary         |
|`close_topic(summary)`          |Fold the current topic into a three-part summary node with an ID                   |
|`return_to_topic(id)`           |Unfold a previous topic and resume it (injecting summaries of work done in between)|
|Classification choices (Stage 1)|Continue / new topic (+relatedness) / return to previous                           |

-----

## 9. Open Questions & Next Steps

1. **Classification accuracy** — how reliably can the main LLM detect pivots vs. continuations? Needs experiments; prompt iteration expected.
1. **Summary freshness** — if a user references content inside an already-summarized topic, does the summary get updated or versioned?
1. **Context weighting on retrieval** — when unfolding a parent topic, how much of it is needed? Full history vs. filtered-by-relevance to the just-finished subtask.
1. **Edge weight tuning** — which signals dominate in practice? Start simple (explicit + functional + embeddings), measure, adjust.
1. **Compression policy** — thresholds for pruning low-score nodes and weak edges.
1. **Prototype plan** — start with a proof-of-concept: main LLM + tailored classification prompt + simple graph store (nodes, weighted edges, three-part summaries), then layer on usage logging and scoring.

-----

## 10. Summary of the Architecture

- **Storage:** directed weighted graph; nodes = topics (conversation + 3-part summary + metadata), edges = typed, weighted relationships built dynamically during classification.
- **Inference:** two-stage — (1) classify continuation/pivot/return with the main LLM + tailored prompt, (2) generate response with active topic in-thread and all other topics folded into an indexed abstract list in the prompt.
- **Agency:** the agent expands, closes, and returns to topics via tools; judgments are trusted by default with natural-language narration and cheap rollback on correction.
- **Scoring:** weighted, usage-aware importance (not raw frequency) drives compression and memory extraction; relationship strength lives on edges, intrinsic properties in node metadata, rejected directions as prunable tagged notes.