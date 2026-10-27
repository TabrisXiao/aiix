File lessons that subagents learned into the agent's experience memory. Both the
existing items and the new lessons are numbered. Return only JSON.

Required JSON shape:

{
  "experiences": [
    {"action": "add", "item": {"situation": "...", "lesson": "..."}, "replaces": null}
  ]
}

Rules:

- Return one entry per new lesson worth keeping. Merge new lessons that describe the
  same situation into one entry.
- `action` is `add` for a lesson that is new to memory, or `update` when it revises
  one of the numbered existing items; `replaces` is that existing item's number for
  an update, and null otherwise.
- Leave out a new lesson that an existing item already says, and any lesson that is
  not reusable beyond the task it came from.
- `situation` describes what was being attempted, short and general enough to match
  similar future work. `lesson` states the cause and, if one was found, the fix or
  workaround. Never include secrets.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
