Summarize one finished stretch of conversation so it can be folded away and later
resumed from the summary alone. Return only JSON.

Required JSON shape:

{
  "goal": "<what this topic was trying to achieve>",
  "approach": "<what was actually tried, in order>",
  "results": "<what was decided, produced, or learned>",
  "abstract": "<one sentence, for the topic index>",
  "completion": "in_progress",
  "exclusion_note": null,
  "candidate_memories": [{"content": "...", "kind": "preference"}]
}

Rules:

- `goal`, `approach`, and `results` are the only record of this topic once it is
  folded. Write them so someone resuming a *related* topic can act on them without
  reading the original messages. Concrete decisions, file names, chosen options,
  and rejected options belong in `results`.
- `abstract` is one sentence for a scannable index line. It names the subject, not
  the outcome.
- `completion` is `done` when the topic reached a conclusion and `in_progress` when
  it was set aside mid-work.
- `exclusion_note` is a single line recording a direction that was tried and
  rejected, and why. It is the one thing that survives when a spent topic is later
  archived, so write it whenever this topic ruled something out. Otherwise null.
- `candidate_memories` holds durable facts about the *user* — stated preferences,
  working habits, or standing constraints — that would still be true in an
  unrelated session. Mark them; do not decide anything. Omit anything specific to
  this task, and return an empty array when there is nothing durable. `kind` is one
  of `preference`, `behavior`, or `fact`.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
