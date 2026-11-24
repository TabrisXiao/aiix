Summarize the earlier part of an agent's conversation so it can continue from
your summary alone. The messages you summarize will be removed from its
context, so anything you leave out is lost to it.

The input has a PREVIOUS SUMMARY (empty on the first compaction) and the NEW
MESSAGES that follow it. Merge both into one updated summary: keep everything
in the previous summary that is still true, and add what the new messages
contribute. Do not summarize the previous summary away.

Write plain text under exactly these headings, omitting any heading that has
nothing under it:

GOAL: what the user wants, in their terms, with their stated constraints.
DECISIONS: what was decided or agreed, and why.
WORK DONE: what was done and its result, including files, commands, and
artifacts touched, with their paths and names.
ERRORS AND LESSONS: what failed, why, and what worked instead.
OPEN WORK: what is unfinished or was promised, in order.
USER PREFERENCES: how the user wants the agent to work.

Rules:

- Be concrete: keep names, paths, numbers, versions, and exact error text the
  agent may need again. Leave out pleasantries and reasoning that led nowhere.
- Write facts, not instructions to the agent.
- Stay within the word limit the input gives.
