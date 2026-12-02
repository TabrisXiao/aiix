# Commands and launch flags

In the input line, plain text is a message to you, `/name` is an AIIX command,
`!cmd` runs a local shell command directly, and `//` or `!!` sends a message that
starts with a literal `/` or `!`. `/help` lists commands. You cannot run these
commands yourself; tell the user which one to type.

## Everyday

| Command | Does |
| --- | --- |
| `/help` | list command families |
| `/status` | session, run, key, and context status |
| `/stop` | interrupt the current run |
| `/compact` | compact the context now: summarize all but the latest exchange (see `context`) |
| `/model [name or number]` | list or select a model |
| `/secret.list`, `/secret.set <name> <value>`, `/secret.clear <name>` | manage credentials |
| `/tool.confirm <signature> approve` (or `reject`) | resolve a paused tool call |
| `/cost.today` | today's billed organization spend |
| `/clear` | clear the screen |
| `/reinit` | reset `config.json` to factory defaults |
| `/exit`, `/quit`, `/q` | quit |

## Runtimes and storage

`/orchestrator.status`, `/runtime.list`, `/runtime.status <id>`,
`/runtime.cancel <id>`, `/runtime.instruction <id> <message>`,
`/runtime.watch [id or all]`, `/runtime.unwatch [id or all]`, `/temp.status`,
`/temp.cleanup`, `/jobs.recover` (recover or discard shell jobs an earlier AIIX run
left unfinished, when the startup question was not answered).

## Direct tool calls

`/core.list_tool_call` lists the tools the user can call directly as
`/core.tool_call.<tool> ...`.

## Debugging

See `debugging` for `/debug.*` and `/agent.dump_*`.

## Launch flags

- `aiix` (TUI): `--load` (pick a saved session to resume), `--replay <path>`,
  `--api_key <key>`, `--load_memory <path>`.
- `aiixc` (CLI): `--api_key <key>`, `--load_memory <path>`, `--log [raw or format]`
  (protocol trace), `--raw` (structured JSON output).
