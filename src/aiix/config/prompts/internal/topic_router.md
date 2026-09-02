Decide how the new user message relates to the conversation's current topic, and
return only JSON.

Required JSON shape:

{
  "action": "continue",
  "target_topic_id": null,
  "new_topic": {"title": "<short name>", "abstract": "<one sentence>"},
  "related": [{"topic_id": "top_...", "kind": "subtask_of"}],
  "salvage": true,
  "confidence": 0.0
}

Actions:

- `continue` — the message belongs to the active topic. Use `new_topic: null` and
  `target_topic_id: null`.
- `pivot` — the message starts genuinely different work. Supply `new_topic` with a
  short title and a one-sentence abstract. Leave `target_topic_id` null.
- `return` — the message resumes one of the listed other topics. Set
  `target_topic_id` to that topic's id. Do not supply `new_topic`.
- `rollback` — the user is objecting that a recent topic change was wrong. Set
  `target_topic_id` to the mistaken topic, choosing only from the rollback
  candidates listed. Set `salvage` to true to fold that topic's messages back into
  the topic they belong to.

Calibration:

- Prefer `continue` when in doubt. An aside, a clarifying question, a complaint, or
  a question *about* the active work is not a pivot.
- A `pivot` needs a real change of subject matter or goal, not a change of step
  inside the same goal.
- An explicit "back to …", "returning to …", or a direct reference to earlier work
  by name is a `return`.
- "No, that's the same thing", "why did you switch topics", or "that wasn't a new
  topic" is a `rollback`.
- `related` is optional and describes how the new or resumed topic connects to
  existing topics. `kind` is one of `subtask_of`, `relates_to`, `blocked_by`, and
  the direction is always "this topic --kind--> the listed topic".
- `confidence` is your honest probability that the action is right, from 0.0 to
  1.0. A pivot or return below the caller's floor is downgraded to `continue`, so
  do not inflate it.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
