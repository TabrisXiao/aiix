Review one finished agent turn in which some tool calls failed, and decide whether
the agent learned anything worth remembering for future work. Failed results are
marked FAILED. Return only JSON.

Required JSON shape:

{
  "experiences": [
    {"action": "add", "item": {"situation": "...", "lesson": "..."}, "replaces": null}
  ]
}

Rules:

- Record a failure only when the turn shows *why* it failed: the agent stated the
  cause, or a later step confirmed it. Return an empty list when no cause was
  identified.
- `situation` describes what was being attempted, short and general enough to match
  similar future work (for example "running grep in PowerShell"). `lesson` states the
  cause and, if the turn found one, the fix or workaround.
- `action` is `add` for a new lesson or `update` when it revises one of the numbered
  existing items; `replaces` is that item's number for an update, and null otherwise.
  Leave out lessons already remembered as written.
- Skip transient problems (timeouts, network errors, rate limits), failures the user
  chose to reject, and bugs in the user's own project that the turn was working on:
  those belong to the task, not to the agent's experience.
- Generalize away details that only matter to this turn: temporary file names,
  session ids, one-off values. Never include secrets.
- Return at most three experiences.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
