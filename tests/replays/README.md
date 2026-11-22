# Checked-in replay cases

Repository replay fixtures live here. `/debug.make_replay <test_name>` writes new
replays to `<AIIX_HOME>/replays` (normally `~/.aiix/replays`) instead. Set
`AIIX_REPLAY_CASES_DIR` to redirect generated cases for an isolated run.

Tool calls normally use `"confirmation": "approve"` or `"reject"` so replay is
fully automatic. A hand-authored interactive TUI case may use
`"confirmation": "manual"`; the replay then pauses at that tool request and lets
the inline option picker resolve it. `user-interaction.json` is the reference case.

Run it from the repository root with:

```powershell
aiix --replay tests/replays/user-interaction.json
```

`iteration-limit.json` exercises the self-checked iteration limit. A coding
subagent runs 20 distinct `echo step N` commands and reaches its area cap. Its
evidence shows no loop, so it gets a self-check and calls
`request_more_iterations`. That confirmation is `manual`: the picker shows its
reason and the system's evidence. Approve it, and the same subagent counts to
step 22 and reports back. Rejecting it is not scripted, so the replay would
stall.

```powershell
aiix --replay tests/replays/iteration-limit.json
```
