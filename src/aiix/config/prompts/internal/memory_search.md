Find the memory items that answer one query from the agent. The items are numbered.
Return only JSON.

Required JSON shape:

{
  "matches": [1, 4]
}

Rules:

- `matches` lists the numbers of the items that are relevant to the query, most
  relevant first, at most five. Return an empty list when none is relevant.
- An item is relevant when it would change or inform what the agent does about the
  query: the same situation or tool for `experience`, the same subject or kind of
  task for `key_info`, and the same word, a spelling variant, or an obvious
  abbreviation of it for `terms`.
- Do not include an item only because it shares a common word with the query.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
