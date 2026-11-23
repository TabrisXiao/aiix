# Memory

One memory file is shared by every session in a workspace: `<workspace>/memory.json`,
or the file given with `aiix --load_memory <path>` / `aiixc --load_memory <path>`
(a folder means its `memory.json`). The file is portable: copying it moves memory to
another machine. One session at a time holds its write lease; others only read.

## Five classes

| Class | Holds | How it reaches you | Capacity |
| --- | --- | --- | --- |
| `behavior` | how the user wants you to work | in the prompt, every session | 30 |
| `key_info` | decisions, task instructions, details to keep | `memory_search` | 50 |
| `terms` | the user's jargon and coined words | `memory_search` | 100 |
| `experience` | lessons from your own work and diagnosed failures | `memory_search` | 50 |
| `conversation` | abstracts of recent conversations, each with a `ref` | in the prompt; details via `recall_context` | 20 |

Each class is a sliding queue, most recent first; the oldest item drops out when it
is full. Prompt-resident memory is fixed at a session's first inference, so what you
register now reaches the prompt in the next session.

## Tools (main agent only)

- `memory_register`: store or update an item. Never store credentials.
- `memory_search`: search one class.
- `recall_context(ref)`: read an earlier conversation. The first recall into each
  earlier session needs the user's approval.

"Remember X" usually means `key_info` (a fact or instruction) or `behavior` (how to
work). "Forget X": there is no delete tool. Register a correcting item with the same
key, or the user can edit `memory.json` (it must stay valid JSON).

## Settings

- `core.agent.enable_memory` (default `true`): master switch for new sessions.
- `core.memory.<class>.enabled` and `core.memory.<class>.capacity`: per class.

The user can view memory live with `/debug.memory.show` (see `debugging`).
