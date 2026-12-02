# Sessions, recovery, and storage

- Each frontend launch starts a new session, unless the user resumes one with
  `aiix --load` (TUI; newest first).
- A session is one JSON file in `<workspace>/sessions/` with its agents,
  transcripts, and settings. Its temp files are in `sessions/<session_id>/temp/`.
- A session's engine and `core.agent` values are fixed when it is created.

## After a restart

- The main agent is recreated idle, with its history.
- If an earlier run left shell jobs unfinished, AIIX asks the user whether to
  recover or discard them (see `shell`). A job's completion reaches its session when
  that session is next opened.
- Unfinished subagents are marked `lost` and never replayed. Start the task again if
  it is still needed.

## Disk space

- `/temp.status` shows temp usage; `/temp.cleanup` deletes eligible inactive
  artifacts after confirmation. Live work is never deleted.
- Automatic retention runs a minute after AIIX starts, then every 5 minutes; its
  limits are in `capacity`.
