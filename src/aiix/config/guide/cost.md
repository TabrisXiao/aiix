# Cost

Two separate figures:

- **Estimates.** The TUI status bar shows `round ~$...` and `session ~$...`:
  provider-reported token usage times bundled price tables. Local estimates only.
  Manual `/compact` summarizer calls add to the session total. The round figure
  and `ctx` continue to describe the last conversational round and main inference.
- **Billed spend.** `/cost.today` asks the providers' admin APIs for the whole
  organization's spend today (UTC). It needs `openai_admin_api_key` and/or
  `claude_admin_api_key` (`/secret.set`). A provider without a key is reported, not
  failed.

To spend less: pick a cheaper model with `/model`, set a cheaper
`classifier_model` / `summarizer_model` for the topic engine, delegate narrowly, and
avoid repeated large file reads.
