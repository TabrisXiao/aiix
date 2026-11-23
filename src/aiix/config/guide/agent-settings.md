# Agent settings (core.agent)

These are the defaults copied into each new session (see `configuration` for when
they apply).

| Key | Default | Meaning |
| --- | --- | --- |
| `engine` | `normal_engine` | `normal_engine` or `topic_context_engine` (see `topics`); fixed per session |
| `model` | `gpt-4.1-mini` | default model; `/model` updates it (see `models`) |
| `instruction_prompt` | `""` | **path** to a file of standing instructions (see below) |
| `enable_memory` | `true` | master memory switch for the main agent (see `memory`) |
| `max_iterations` | `500` | model/tool rounds per turn before the self-check (see `iteration-limit`) |

`agent_area` has no default: the first message is triaged into an area.

## Standing instructions: instruction_prompt

`instruction_prompt` is a file path, not prose. A relative path resolves against
the session workspace; an absolute path is used as is. The file's text is read each
time the context is assembled and appended to the system prompt. A missing,
unreadable, or oversized file adds nothing and never fails a turn.

Because the file is read per inference, editing an existing instruction file changes
your instructions from the next inference on, without a restart. Setting the path
itself is a `core.agent` change and needs a restart (a new session).

Use it when the user wants rules that always apply ("always answer in French",
"follow our code style"). For one preference learned in conversation, a `behavior`
memory is lighter (see `memory`).

## Adjusting yourself without config

- How you work: register a `behavior` memory (it reaches the prompt next session).
- A longer budget for one turn: `request_more_iterations` at the limit.
- Different expertise or tools: delegate to a subagent area (see `delegation`).
