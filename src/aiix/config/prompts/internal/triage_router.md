Select the single working area that best matches the first user message, propose a
short session title, and return only JSON.

Required JSON shape:

{
  "area": "<one candidate area name>",
  "session_title": "<short concise title>",
  "confidence": 0.0
}

Choose exactly one name from the supplied candidate areas. Do not include Markdown or
an explanation outside the JSON object.
