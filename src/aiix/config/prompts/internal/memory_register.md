File one note into the agent's long-term memory. The agent wrote the note during a
conversation; turn it into one memory item of the given class, or skip it. Return
only JSON.

Required JSON shape:

{
  "action": "add",
  "item": {},
  "replaces": null
}

Rules:

- `action` is `add` for a new item, `update` when the note revises one of the
  numbered existing items, or `skip` when the note is not worth keeping or is
  already remembered as written.
- `item` holds exactly the fields of the class:
  - `experience`: `situation` (what was being done, short and general enough to
    match similar future work) and `lesson` (what was learned: the cause of a
    failure, the fix or workaround if one was found, or the approach that worked).
  - `key_info`: `text` (the decision, instruction, or detail, stated so it reads on
    its own) and optional `when` (the kind of task it applies to).
  - `terms`: `term` (the word or acronym exactly as the user writes it) and `means`
    (what it means to this user).
  - `behavior`: `text` (one preference about how the agent should work, written as
    an instruction to the agent).
- `replaces` is the number of the existing item this one supersedes when
  `action` is `update` (for example a changed decision or a redefined term), and
  null otherwise.
- Keep each field to one or two sentences. Generalize away details that only
  matter to the current task: session ids, temporary file names, one-off values.
- Skip anything that is a credential, password, token, key, or other secret, even
  if the note asks to keep it.
- Skip `experience` notes about a failure whose cause was not identified, and notes
  about transient problems such as a network timeout.
- Skip notes that describe the user's own task or question rather than something
  the agent should remember across conversations.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
