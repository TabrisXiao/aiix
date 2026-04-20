# aiix Smoke Test

## Purpose

This document explains the simplest way to exercise the current `stdio` backend without needing a live OpenAI API call.

## Recommended Path

Run the smoke script from the repository root:

```powershell
py -3.12 scripts/smoke_stdio.py
```

What it does:

- starts the backend in `stdio` mode
- enables the mock model backend through environment variables
- sends `request.backend.status_check`
- sends `request.session.create`
- sends `request.run.message`
- verifies that a final response is returned

## Interactive CLI

You can also test the backend end to end through the interactive CLI.

Start it like this from the repository root:

```powershell
py -3.12 aiix.cli
```

Formatted logging prints protocol envelopes in orange:

```powershell
py -3.12 aiix.cli --log
```

You can override the session API key on startup:

```powershell
py -3.12 aiix.cli --api_key=YOUR_API_KEY
```

Useful note for local testing without a real API call:

```powershell
$env:AIIX_MODEL_BACKEND='mock'
py -3.12 aiix.cli --log raw
```

Raw logging keeps the full JSON payload view:

```powershell
py -3.12 aiix.cli --log raw
```

The formatted mode is only a scaffold right now. It keeps one progress line per
request and updates that line as matching backend messages arrive.

## Mock Tool Stream Test

You can also verify that the CLI prints streamed tool stdout/stderr from the
mock backend:

```powershell
py -3.12 scripts/test_cli_mock_stream.py
```

## Notes

- the smoke script uses a temporary data directory
- the smoke script does not require a real API key
- OpenAI remains the default real runtime provider when the mock mode env var is not set
