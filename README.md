# aiix

AIIX is an AI agent assistant that runs locally in your terminal. Chat with it, and
it plans the work, runs commands, writes code, researches the web and keeps track
of what it learns, while your sessions and data stay on your own machine.

## Features

- **Your choice of models.** Works with OpenAI and Anthropic models. Switch models
  at any time, or add your own model entries in the configuration. API keys are
  kept in your system's credential vault.
- **An assistant that delegates.** The main assistant hands coding, running
  commands, code review and web research to focused helper agents, so the
  conversation stays clear.
- **Background work.** Long commands and builds can run in the background and are
  picked back up after a restart.
- **Memory.** AIIX remembers your preferences, project facts and lessons learned
  across sessions, and brings up what is relevant when you need it. You can
  inspect it or turn it off.
- **Document library (optional).** Store your own documents, including PDF and
  Word files, then search, organize and version them with the assistant's help.
- **Long conversations.** Context is condensed automatically as a conversation
  grows, and an optional topic mode keeps long sessions focused.
- **Saved sessions.** Every session is saved and can be resumed later.
- **Transparency.** See context usage and cost as you go, and open a live view of
  what the assistant sees.
- **Extensible.** Optional modules add new capabilities.

## Requirements

- Python 3.14 or later
- an OpenAI or Anthropic API key

## Install

From the repository root:

```powershell
python -m pip install -e ".[tui]"
```

For PDF and Word support in the document library, install `".[tui,xlibrary]"`
instead.

## Getting started

Provide an API key and start AIIX:

```powershell
$env:OPENAI_API_KEY = "..."
aiix
```

You can also set keys inside AIIX with `/secret.set`. Choose a model with
`/model`, and type `/help` to see the available commands. To configure anything,
just ask the assistant: it knows its own settings and features.

A plain terminal version is available as `aiixc`.

## License

AIIX is licensed under the [Apache License, Version 2.0](LICENSE).
