# Maintaining this guide

This guide is AIIX's description of itself. It must match what AIIX actually does.
When AIIX changes in a way a user would notice (a new or changed setting, command,
launch flag, tool, module, or capability), update the guide in the same change.

## Where it lives

- In the AIIX repository: `src/aiix/config/guide/`.
- In an installation: the `guide/` folder of the `aiix.config` package. Find it with
  `python -c "import aiix.config, pathlib; print(pathlib.Path(aiix.config.__file__).parent / 'guide')"`.
  With an editable install (`pip install -e .`) this is the repository folder, and
  edits apply from the next `aiix_guide` call. A regular install is overwritten on
  upgrade, so make lasting changes in the repository.

Two levels:

- `index.md`: one table row per topic, in the form
  `` | `topic-id` | Covers | Read it when the user wants to... | ``.
- `<topic-id>.md`: that topic's details.

## Updating an existing topic

1. Find the topic in the index whose "Covers" matches the change.
2. Edit its page: the key or command, its default, what it does, when the change
   takes effect (restart, new session, or at once), and how to make it.
3. If the topic's scope changed, update its index row too.

## Adding a new topic

Add one only when no existing topic fits. Otherwise extend the nearest one.

1. Pick an id: lowercase words joined by `-` (for example `voice-input`). The tool
   refuses any other form.
2. Create `<topic-id>.md`. Start with a `# Title` line, then short sections. Begin
   with what the feature does, then how to turn it on or use it, then the settings
   with their defaults.
3. Add its row to the index table. The first cell must be the id in backticks. A
   page without a row, or a row without a page, cannot be read and fails the test.
4. To point to another topic, write the word "see" followed by its id in
   backticks, as the other pages do. The test checks that every such reference
   names a real topic.

## Style

- Write for an agent deciding what to do: facts, keys, commands, and limits, not
  design history or internals.
- Keep each page short, about one screen. Split it if it grows past that.
- Give exact names: config paths such as `core.shell.confirm_side_effecting`,
  commands such as `/model`, and tool names.
- Say who acts. The user types commands and secrets; you edit files only after
  the user agrees (see `configuration`).
- Never put secrets, personal data, or machine-specific paths in the guide.

## Checking

In the repository, run `python scripts/test_aiix_guide.py`. It checks that the index
and the pages match one-to-one, that every page starts with a title, and that
cross-references resolve. Then read the new page once through `aiix_guide`.

If you cannot edit the guide (for example in a regular install), tell the user what
is out of date and what the page should say.
