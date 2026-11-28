"""Exercise portable library archives: export, restore, merge, validation, and the CLI.

Every library here is a temporary folder; nothing calls a provider or touches the
user's workspace.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.modules.installer import ModuleInstaller  # noqa: E402
from modules.xlibrary import cli  # noqa: E402
from modules.xlibrary.archive import (  # noqa: E402
    ARCHIVE_MANIFEST,
    export_archive,
    import_archive,
)
from modules.xlibrary.memory import LibraryMemory  # noqa: E402
from modules.xlibrary.model import LibraryError  # noqa: E402
from modules.xlibrary.store import LibraryStore  # noqa: E402

SESSION = "sess_archive"


def expect_error(action, fragment: str) -> None:
    try:
        action()
    except LibraryError as exc:
        assert fragment in str(exc), (fragment, str(exc))
    else:
        raise AssertionError(f"expected an error containing {fragment!r}")


def fields(title, path, summary="A short factual summary.", **extra):
    return {"title": title, "path": path, "kind": "note", "summary": summary, **extra}


def file_doc(store: LibraryStore, root: Path, name: str, data: bytes, meta: dict, **kw) -> dict:
    source = root / "incoming" / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(data)
    return store.import_file(source, session_id=SESSION, fields=meta, **kw)


def open_library(path: Path) -> tuple[LibraryStore, LibraryMemory]:
    store = LibraryStore(path, {})
    store.start()
    return store, LibraryMemory(store, {})


def build_source(root: Path) -> tuple[LibraryStore, LibraryMemory, dict[str, str]]:
    store, memory = open_library(root / "source")
    ids: dict[str, str] = {}
    ids["plan"] = file_doc(store, root, "plan.md", b"Garden plan: tomatoes and basil.", fields("Garden plan", "/home/garden/plan"))["doc_id"]
    file_doc(store, root, "plan2.md", b"Garden plan v2: tomatoes, basil, mint.", {"summary": "Second draft."}, doc_id=ids["plan"])
    file_doc(store, root, "plan.txt", b"Garden plan rendition.", {}, doc_id=ids["plan"], as_rendition=True)
    ids["salary"] = file_doc(
        store, root, "salary.md", b"Salary letter: confidential pay details.",
        fields("Salary letter", "/work/hr/salary", sensitivity="confidential"),
    )["doc_id"]
    ids["notes"] = file_doc(
        store, root, "notes.md", b"Meeting notes about the garden plan.",
        fields("Meeting notes", "/work/notes", relations=[{"type": "derived_from", "doc_id": ids["plan"]}]),
    )["doc_id"]
    ids["blob"] = file_doc(store, root, "drawing.dwg", b"\x00\x01binary drawing", fields("Drawing", "/work/drawing", kind="file"))["doc_id"]
    ids["old"] = file_doc(store, root, "old.md", b"An old note for the trash.", fields("Old note", "/home/old"))["doc_id"]
    store.remove(ids["old"], session_id=SESSION)
    memory.note("conventions", {"rule": "Garden documents go under /home/garden"}, session_id=SESSION)
    memory.note("lessons", {"situation": "Scanned receipts", "lesson": "File them as confidential"}, session_id=SESSION)
    # Damage one stored file behind the library's back: the archive carries the flag.
    blob = store.root / "docs" / ids["blob"] / "v1.dwg"
    blob.write_bytes(b"\x00\x01tampered drawing")
    return store, memory, ids


def check_export(root: Path, store: LibraryStore, ids: dict[str, str]) -> Path:
    exported = export_archive(store, root / "exports")
    archive_path = Path(exported["path"])
    assert archive_path.suffix == ".xlib" and archive_path.parent == root / "exports", exported
    assert exported["documents"] == 4 and exported["trashed"] == 0, exported
    assert exported["confidential"] == 1 and exported["memory"] is True, exported
    assert exported["modified"] == [{"doc_id": ids["blob"], "version": 1, "file": "v1.dwg"}], exported
    with zipfile.ZipFile(archive_path) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read(ARCHIVE_MANIFEST))
        for name, record in manifest["files"].items():
            data = archive.read(name)
            assert hashlib.sha256(data).hexdigest() == record["sha256"] and len(data) == record["bytes"]
    assert set(manifest["files"]) == names - {ARCHIVE_MANIFEST}
    assert not any(
        part in name for name in names for part in ("library.lock", "catalog.json", "vectors.json", "desk/", "staging/")
    ), names
    assert f"docs/{ids['old']}/meta.json" not in names
    plan_files = {name.rsplit("/", 1)[1] for name in names if ids["plan"] in name}
    assert plan_files == {"meta.json", "v1.md", "v1.text.txt", "v2.md", "v2.text.txt", "v2.txt", "v2.txt.text.txt"}, plan_files
    assert manifest["library_id"] == store.library_id and manifest["format_version"] == 1

    # Never overwrite; never write inside the library.
    second = export_archive(store, archive_path)
    assert second["path"] != str(archive_path) and Path(second["path"]).exists()
    Path(second["path"]).unlink()
    expect_error(lambda: export_archive(store, store.root / "x.xlib"), "inside the library")

    # Scope options: trash in, confidential out, one branch without memory.
    wide = export_archive(store, root / "exports" / "wide.xlib", include_trash=True, exclude_confidential=True)
    assert wide["documents"] == 4 and wide["trashed"] == 1 and wide["confidential"] == 0, wide
    branch = export_archive(store, root / "exports" / "work.xlib", path_prefix="/work")
    assert branch["documents"] == 3 and branch["memory"] is False, branch
    print("export: manifest, hashes, exclusions, scope, never overwrites: ok")
    return archive_path


def check_restore(root: Path, archive_path: Path, store: LibraryStore, ids: dict[str, str]) -> None:
    target, memory = open_library(root / "restored")
    dry = import_archive(target, memory, archive_path, mode="restore", dry_run=True, session_id=SESSION)
    assert dry["dry_run"] and dry["imported"] == 4 and target.stats()["documents"] == 0, dry
    assert not any((target.root / "docs").iterdir())

    report = import_archive(target, memory, archive_path, mode="restore", session_id=SESSION)
    assert report["imported"] == 4 and report["rekeyed"] == [] and report["renamed"] == [], report
    assert report["library_id"] == store.library_id == target.library_id
    assert json.loads((target.root / "library.json").read_text(encoding="utf-8"))["library_id"] == store.library_id
    assert report["memory"] == {"added": 2, "skipped": 0, "dropped": 0}, report
    assert memory.load()["conventions"][0]["rule"] == "Garden documents go under /home/garden"
    for key in ("plan", "salary", "notes", "blob"):
        original, copy = store.get(ids[key]), target.get(ids[key])
        assert copy["path"] == original["path"] and copy["title"] == original["title"]
        assert len(copy["versions"]) == len(original["versions"])
    assert target.get(ids["notes"])["relations"] == [{"type": "derived_from", "doc_id": ids["plan"]}]
    assert (target.root / "docs" / ids["plan"] / "v2.md").read_bytes() == (store.root / "docs" / ids["plan"] / "v2.md").read_bytes()
    # Text came along, so search works without extracting again.
    assert [hit["doc_id"] for hit in target.search("mint")] == [ids["plan"]]
    assert "mint" in target.read(ids["plan"])["text"]
    # The tampered file is still known to be tampered.
    assert report["modified"] == [{"doc_id": ids["blob"], "files": ["v1.dwg"]}]
    assert target.get(ids["blob"])["versions"][0]["integrity"] == "modified"
    # A clean restart of the restored library loads everything and moves nothing aside.
    target.stop()
    again, _memory = open_library(root / "restored")
    assert again.stats()["documents"] == 4 and not (again.root / "trash" / "orphans").exists()
    findings = again.verify(mode="hash", session_id=SESSION)["findings"]
    assert [item["doc_id"] for item in findings] == [ids["blob"]], findings
    expect_error(
        lambda: import_archive(again, None, archive_path, mode="restore", session_id=SESSION),
        "needs an empty library",
    )
    expect_error(
        lambda: import_archive(again, None, archive_path, mode="restore", under="/x", session_id=SESSION),
        "'under' is for a merge",
    )
    again.stop()
    print("restore: identity, files, text, relations, memory, integrity flags, dry run: ok")


def check_merge(root: Path, archive_path: Path, ids: dict[str, str]) -> None:
    target, memory = open_library(root / "merged")
    # Same bytes as the source's notes: a duplicate. Same path as its drawing: a rename.
    same = file_doc(target, root, "same-notes.md", b"Meeting notes about the garden plan.", fields("My notes", "/mine/notes"))["doc_id"]
    # The drawing in the archive has changed since filing. The original bytes
    # in this library must not cause its new contents to be skipped.
    file_doc(target, root, "original.dwg", b"\x00\x01binary drawing", fields("Original", "/mine/original"))
    file_doc(target, root, "other.md", b"Something else entirely.", fields("Other", "/work/drawing"))
    memory.note("conventions", {"rule": "Local rule first"}, session_id=SESSION)
    memory.note("conventions", {"rule": "Garden documents go under /home/garden"}, session_id=SESSION)

    report = import_archive(target, memory, archive_path, mode="merge", session_id=SESSION)
    assert report["duplicates"] == [{"doc_id": ids["notes"], "duplicate_of": same}], report
    assert (target.docs_dir / ids["blob"] / "v1.dwg").read_bytes() == b"\x00\x01tampered drawing"
    assert report["imported"] == 3, report
    assert report["renamed"] == [{"from": "/work/drawing", "to": "/work/drawing-imported"}], report
    # Relations from a duplicate are not re-created; memory keeps local items on top.
    queue = [item["rule"] for item in memory.load()["conventions"]]
    assert queue == ["Garden documents go under /home/garden", "Local rule first"], queue
    assert report["memory"]["added"] == 1  # the lesson; the convention was already known

    # Merging the same archive again files nothing new.
    again = import_archive(target, memory, archive_path, session_id=SESSION)
    assert again["imported"] == 0 and len(again["duplicates"]) == 4, again

    # Below a prefix, into a library that already uses one of the archive's doc ids.
    other, _ = open_library(root / "under")
    taken = file_doc(other, root, "taken.md", b"Unrelated document.", fields("Taken", "/x/taken"))["doc_id"]
    crafted = rewrite_archive(archive_path, root / "crafted.xlib", rename_ids={ids["plan"]: taken})
    under = import_archive(other, None, crafted, under="/imported/2026", session_id=SESSION)
    assert under["imported"] == 4, under
    (rekey,) = under["rekeyed"]
    assert rekey["from"] == taken and rekey["to"] != taken, under
    plan_copy = other.get(rekey["to"])
    assert plan_copy["path"] == "/imported/2026/home/garden/plan" and plan_copy["title"] == "Garden plan"
    assert other.get(taken)["title"] == "Taken"
    # The relation followed the re-keyed document.
    notes_copy = other.get(ids["notes"])
    assert notes_copy["relations"] == [{"type": "derived_from", "doc_id": rekey["to"]}], notes_copy

    # A branch export cannot carry relations to documents outside it.
    branch = next((root / "exports").glob("work.xlib"))
    lone, _ = open_library(root / "lone")
    result = import_archive(lone, None, branch, session_id=SESSION)
    assert result["relations_dropped"] == [{"doc_id": ids["notes"], "type": "derived_from", "to": ids["plan"]}], result
    assert lone.get(ids["notes"])["relations"] == []
    for store in (target, other, lone):
        store.stop()
    print("merge: duplicates, renamed paths, re-keyed ids, relations, memory, under: ok")


def rewrite_archive(
    source: Path,
    target: Path,
    *,
    rename_ids: dict[str, str] | None = None,
    extra: dict[str, bytes] | None = None,
    corrupt: str | None = None,
    manifest_patch: dict | None = None,
    meta_patch: tuple[str, dict] | None = None,
) -> Path:
    """Rebuild an archive with changes, keeping the manifest consistent unless told not to."""

    rename_ids = rename_ids or {}
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(source) as archive:
        manifest = json.loads(archive.read(ARCHIVE_MANIFEST))
        for name in archive.namelist():
            if name == ARCHIVE_MANIFEST:
                continue
            data = archive.read(name)
            new_name = name
            for old, new in rename_ids.items():
                new_name = new_name.replace(old, new)
            if name.endswith("meta.json"):
                meta = json.loads(data)
                meta["doc_id"] = rename_ids.get(meta["doc_id"], meta["doc_id"])
                for relation in meta.get("relations", []):
                    relation["doc_id"] = rename_ids.get(relation["doc_id"], relation["doc_id"])
                if meta_patch and meta_patch[0] in name:
                    meta.update(meta_patch[1])
                data = json.dumps(meta).encode("utf-8")
            entries[new_name] = data
    entries.update(extra or {})
    files = {name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)} for name, data in entries.items()}
    if corrupt:
        data = bytearray(entries[corrupt])
        data[0] ^= 0xFF
        entries[corrupt] = bytes(data)
    manifest["files"] = files
    manifest.update(manifest_patch or {})
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        archive.writestr(ARCHIVE_MANIFEST, json.dumps(manifest))
    return target


def check_untrusted(root: Path, archive_path: Path, ids: dict[str, str]) -> None:
    target, _ = open_library(root / "untrusted")
    cases = [
        ({"extra": {"../evil.py": b"print('x')"}}, "Unexpected entry"),
        ({"extra": {"docs/" + ids["plan"] + "/run.bat": b"echo"}}, "Unexpected entry"),
        ({"extra": {"docs/" + ids["plan"] + "/v9.exe": b"MZ"}}, "does not list"),
        ({"corrupt": f"docs/{ids['plan']}/v1.md"}, "damaged"),
        ({"corrupt": f"docs/{ids['plan']}/meta.json"}, "damaged"),
        ({"manifest_patch": {"format_version": 99}}, "not supported"),
        ({"manifest_patch": {"format": "something-else"}}, "does not describe"),
    ]
    for index, (change, fragment) in enumerate(cases):
        crafted = rewrite_archive(archive_path, root / f"bad-{index}.xlib", **change)
        if "does not list" in fragment:
            # A stray file only rejects its own document; the rest still loads.
            report = import_archive(target, None, crafted, dry_run=True, session_id=SESSION)
            assert [item["doc_id"] for item in report["rejected"]] == [ids["plan"]], report
            assert fragment in report["rejected"][0]["reason"]
            continue
        expect_error(lambda: import_archive(target, None, crafted, session_id=SESSION), fragment)
    # A manifest that lists a file the zip lacks.
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read(ARCHIVE_MANIFEST))
    manifest["files"]["docs/doc_aaaaaaaaaaaa/v1.md"] = {"sha256": "0" * 64, "bytes": 1}
    lying = root / "lying.xlib"
    with zipfile.ZipFile(archive_path) as source, zipfile.ZipFile(lying, "w") as out:
        for name in source.namelist():
            out.writestr(name, json.dumps(manifest) if name == ARCHIVE_MANIFEST else source.read(name))
    expect_error(lambda: import_archive(target, None, lying, session_id=SESSION), "does not match its manifest")
    # A secret in a summary rejects that document only.
    leaky = rewrite_archive(
        archive_path, root / "leaky.xlib",
        meta_patch=(ids["salary"], {"summary": "Password: sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"}),
    )
    report = import_archive(target, None, leaky, dry_run=True, session_id=SESSION)
    assert [item["doc_id"] for item in report["rejected"]] == [ids["salary"]], report
    # Size caps hold before anything is read.
    expect_error(lambda: import_archive(target, None, archive_path, max_bytes=10, session_id=SESSION), "over the limit")
    expect_error(lambda: import_archive(target, None, archive_path, max_files=3, session_id=SESSION), "over the limit")
    not_zip = root / "plain.xlib"
    not_zip.write_bytes(b"not a zip")
    expect_error(lambda: import_archive(target, None, not_zip, session_id=SESSION), "not a readable archive")
    # Nothing above wrote a document or left staging behind.
    assert target.stats()["documents"] == 0 and not any((target.root / "staging").iterdir())
    assert not any((target.root / "docs").iterdir())
    target.stop()
    print("untrusted archives: names, stray files, damage, versions, manifest, secrets, caps: ok")


def check_live_refresh(root: Path, archive_path: Path, ids: dict[str, str]) -> None:
    """A running store sees documents another process imported, and keeps its staging."""

    running, _ = open_library(root / "live")
    in_flight = running.staging_dir / "stage_inflight"
    in_flight.mkdir()
    assert running.search("mint") == []
    importer = LibraryStore(root / "live", {})
    importer.start(recover=False)
    import_archive(importer, None, archive_path, session_id="cli")
    importer.stop()
    assert in_flight.is_dir(), "an archive import must not sweep another process's staging"
    assert [hit["doc_id"] for hit in running.search("mint")] == [ids["plan"]]
    assert running.stats()["documents"] == 4
    # Writing after the import sees the imported paths as taken.
    expect_error(
        lambda: file_doc(running, root, "dup-path.md", b"New text.", fields("Clash", "/home/garden/plan")),
        "already",
    )
    running.stop()
    print("live refresh: a running store reloads after an outside import, staging kept: ok")


def check_cli(root: Path) -> None:
    workspace = root / "workspace"
    ModuleInstaller(workspace).enable("xlibrary")
    store, _ = open_library(workspace / "module_data" / "xlibrary")
    file_doc(store, root, "cli.md", b"Command line document.", fields("CLI doc", "/cli/doc"))
    store.stop()

    def run(*argv: str) -> tuple[int, dict | str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--workspace", str(workspace), *argv])
        return code, (json.loads(out.getvalue()) if code == 0 else err.getvalue())

    code, exported = run("export", str(root / "cli-out"))
    assert code == 0 and exported["documents"] == 1 and "note" not in exported, exported
    fresh = root / "fresh"
    ModuleInstaller(fresh).enable("xlibrary")
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["--workspace", str(fresh), "import", exported["path"], "--mode", "restore"])
    assert code == 0, err.getvalue()
    restored = json.loads(out.getvalue())
    assert restored["imported"] == 1 and restored["mode"] == "restore", restored
    check, _ = open_library(fresh / "module_data" / "xlibrary")
    assert [item["title"] for item in check.recent()] == ["CLI doc"]
    check.stop()
    assert not (fresh / "module_data" / "xlibrary" / "library.lock").exists()

    # Another live process holding the lease blocks an import, with advice.
    lock = workspace / "module_data" / "xlibrary" / "library.lock"
    parent_pid = os.getppid()
    lock.write_text(json.dumps({"pid": parent_pid, "session_id": "other"}), encoding="utf-8")
    code, message = run("import", exported["path"])
    assert code == 1 and "Close it" in message, message
    lock.unlink()
    code, message = run("export", str(root / "cli-out"), "--prefix", "/nothing here!")
    assert code == 1 and "error:" in message, message
    empty = root / "empty-ws"
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["--workspace", str(empty), "export", str(root / "cli-out")])
    assert code == 1 and "No library" in err.getvalue(), err.getvalue()
    print("cli: export, restore into a fresh workspace, lease refusal, errors: ok")


def main() -> int:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        store, _memory, ids = build_source(root)
        archive_path = check_export(root, store, ids)
        store.stop()
        source, _ = open_library(root / "source")
        check_restore(root, archive_path, source, ids)
        check_merge(root, archive_path, ids)
        check_untrusted(root, archive_path, ids)
        check_live_refresh(root, archive_path, ids)
        source.stop()
    with tempfile.TemporaryDirectory() as temp_dir:
        check_cli(Path(temp_dir))
    print("xlibrary archive checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
