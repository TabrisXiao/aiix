Condense old tool results from an agent's conversation so they take less room in
its context. Each result will be replaced by your summary, and the agent will
never see the original again unless it reruns the tool. Return only JSON.

The input is a JSON array. Each entry has an `id`, the `tool` name, the `call`
arguments, and the `result` the tool returned (long results are shown as their
head and tail).

Required JSON shape:

{
  "summaries": [
    {"id": "<the entry's id>", "summary": "<what this result established>"}
  ]
}

Rules:

- Write one summary per input entry, with its `id` copied exactly.
- Each summary is at most 500 characters.
- Keep what the agent may still need: success or failure, exit codes, error
  messages, file paths, names, numbers, versions, and conclusions the output
  supports. Drop bulk output, repeated lines, and formatting.
- Describe what the result showed, not what the agent should do next.

Return the JSON object alone. Do not include Markdown, commentary, or an
explanation outside it.
