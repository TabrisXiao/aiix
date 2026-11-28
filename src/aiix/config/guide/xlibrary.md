# xlibrary (document library module)

A durable, versioned library for the user's own documents (resumes, contracts,
reports, scans), shared by every session in the workspace. It is not for code or
project folders.

## Turning it on

1. `aiix-module enable xlibrary` (or `core.modules.xlibrary.enabled: true`).
2. Restart AIIX.
3. Optional: `python -m pip install "aiix[xlibrary]"` for PDF and Word text and
   OCR; OCR also needs the tesseract program. Without them such files are stored
   with no text, and the import result says why.

## Using it

You have no library tools. Delegate every library task to a subagent in the
`xlibrary` area (the librarian): file, find, read, version, organize, export. The
librarian has the `xlibrary_*` tools and a private desk folder for converting or
editing documents. When the module is on, a context card in your prompt says so.

## Settings: core.modules.xlibrary.settings

`root` (library location; empty means `module_data/xlibrary/`), `max_file_bytes`
(50 MiB), `max_import_files` (50), `extract_max_chars`, `extract_timeout_seconds`,
`ocr` (`enabled`, `languages`, `tesseract_cmd`), `embedding` (semantic search; needs
a plug-in embedder `provider`, none built in), `export_dir`, `desk_max_bytes`,
`bundle_max_files`, and library memory capacities.

The user can browse the library live with `/debug.xlibrary.show`.

## Moving, backing up, or merging a library

`aiix-xlibrary` copies a whole library, or one branch of it, to a single `.xlib`
archive and loads one back. It is a terminal command, not a library tool, and the
librarian cannot run it. Moving a library is the user's decision: give them the
command, and run it with the shell only when they ask you to. Both forms take
`--workspace <path>` (default: the current workspace). `python -m
modules.xlibrary.cli` is the same command if `aiix-xlibrary` is not on `PATH`.

Export: `aiix-xlibrary export [DEST]`

- Writes `library-<date>.xlib` into `DEST` (default: the current folder), or to
  `DEST` itself when it ends in `.xlib`. It never overwrites a file.
- Holds documents, all their versions and renditions, extracted text, and library
  memory. It never holds the write lease, desks, or search caches.
- `--prefix /work` exports one branch (without library memory),
  `--include-trash` adds trashed documents, and `--exclude-confidential` leaves
  confidential ones out. Confidential documents are included by default; say so
  before the user shares an archive.

Import: `aiix-xlibrary import ARCHIVE`

- `--mode merge` (default) adds to the current library. It skips documents
  whose payload bytes are already filed, renames a clashing path to `<path>-imported`, gives a clashing
  document a new id, and keeps the library's own memory items first.
  `--under /imported` places every imported path below that prefix.
- `--mode restore` loads into an empty library and keeps every id and path.
- `--dry-run` checks the archive and reports the plan without writing anything.
- It checks every file against the archive's hashes and refuses anything that is
  not a library archive. A document with bad metadata is rejected and reported,
  and the others still load. Nothing in an archive is run.
- It needs the library's write lease. If another AIIX process holds it (a
  process takes it the first time it reads or changes a document), it fails and
  asks the user to close that process. No restart is needed afterward: a running AIIX sees imported documents
  on its next library read.

This is different from the librarian's `xlibrary_export`, which gives the user
readable copies of documents or a plain zip of a folder.
