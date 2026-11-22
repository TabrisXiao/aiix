"""Exercise the xlibrary store: layout, versions, dedup, trash, recovery, lease, verify."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from modules.xlibrary.model import LibraryError, normalize_path  # noqa: E402
from modules.xlibrary.store import LibraryStore  # noqa: E402

SESSION = "sess_store_test"


def expect_error(action, fragment: str) -> None:
    try:
        action()
    except LibraryError as exc:
        assert fragment in str(exc), (fragment, str(exc))
        return
    raise AssertionError(f"expected LibraryError containing {fragment!r}")


def fields(**overrides):
    values = {
        "title": "Base resume",
        "path": "/career/resumes/base",
        "kind": "resume",
        "summary": "Jane's base resume: backend engineer, Python and Go.",
        "tags": ["career"],
    }
    values.update(overrides)
    return values


def check_paths() -> None:
    assert normalize_path(" /Career/Resumes/Acme 2026/ ") == "/career/resumes/acme-2026"
    expect_error(lambda: normalize_path("/"), "at least one segment")
    expect_error(lambda: normalize_path("/a/../b"), "may contain only")
    expect_error(lambda: normalize_path("/a/b?c"), "may contain only")


def check_store(root: Path) -> None:
    data = root / "data"
    store = LibraryStore(data, {"max_file_bytes": 2048})
    store.start()
    manifest = json.loads((data / "library.json").read_text(encoding="utf-8"))
    assert manifest["library_id"].startswith("lib_")
    for name in ("docs", "trash", "staging"):
        assert (data / name).is_dir()

    resume = root / "resume.md"
    resume.write_text("# Jane Doe\nSenior backend engineer at Acme.\nPython, Go.\n", encoding="utf-8")
    created = store.import_file(resume, session_id=SESSION, fields=fields())
    assert created["status"] == "created" and created["version"] == 1
    base_id = created["doc_id"]
    folder = data / "docs" / base_id
    assert {item.name for item in folder.iterdir()} == {"meta.json", "v1.md", "v1.text.txt"}
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta["versions"][0]["source"]["kind"] == "user_file"
    assert meta["versions"][0]["source"]["session_id"] == SESSION
    assert meta["versions"][0]["source"]["original_name"] == "resume.md"
    lock = json.loads((data / "library.lock").read_text(encoding="utf-8"))
    assert lock["pid"] == os.getpid()

    # Identical bytes are reported, not stored, unless asked.
    duplicate = store.import_file(resume, session_id=SESSION, fields=fields(path="/x/y"))
    assert duplicate["status"] == "duplicate"
    assert duplicate["duplicate_of"]["doc_id"] == base_id
    copy = store.import_file(
        resume,
        session_id=SESSION,
        fields=fields(path="/archive/base-copy", relations=[{"type": "same_as", "doc_id": base_id}]),
        allow_duplicate=True,
    )
    assert copy["status"] == "created"

    # A path belongs to one live document; a new version keeps the document.
    expect_error(
        lambda: store.write_text("other", media_type="text/plain", session_id=SESSION, fields=fields()),
        "already",
    )
    resume.write_text("# Jane Doe\nStaff backend engineer at Acme.\n", encoding="utf-8")
    second = store.import_file(resume, session_id=SESSION, fields={"summary": "Updated base resume."}, doc_id=base_id)
    assert second["status"] == "version_added" and second["version"] == 2
    document = store.get(base_id)
    assert document["current_version"] == 2 and document["summary"] == "Updated base resume."
    assert [item["version"] for item in document["versions"]] == [1, 2]

    # Renditions attach to a version; a second one of the same format is refused.
    pdf = root / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 not really a pdf")
    rendition = store.import_file(pdf, session_id=SESSION, fields={}, doc_id=base_id, as_rendition=True)
    assert rendition["status"] == "rendition_added" and rendition["file"] == "v2.pdf"
    pdf.write_bytes(b"%PDF-1.4 different bytes")
    expect_error(
        lambda: store.import_file(pdf, session_id=SESSION, fields={}, doc_id=base_id, as_rendition=True),
        "never an in-place update",
    )
    v1_pdf = store.import_file(
        pdf, session_id=SESSION, fields={}, doc_id=base_id, as_rendition=True, version=1
    )
    assert v1_pdf["file"] == "v1.pdf"

    # Agent-written text, relations, and validation.
    tailored = store.write_text(
        "# Jane Doe\nTailored for Acme's backend role.",
        media_type="text/markdown",
        session_id=SESSION,
        fields=fields(
            title="Resume - Acme",
            path="/career/resumes/acme-2026",
            summary="Acme-tailored resume.",
            relations=[{"type": "derived_from", "doc_id": base_id}],
        ),
    )
    tailored_id = tailored["doc_id"]
    assert store.get(tailored_id)["versions"][0]["source"]["kind"] == "agent_written"
    expect_error(
        lambda: store.write_text("x", media_type="text/plain", session_id=SESSION, fields=fields(path="/n", relations=[{"type": "derived_from", "doc_id": "doc_aaaaaaaaaaaa"}])),
        "No document",
    )
    expect_error(
        lambda: store.write_text("x", media_type="text/plain", session_id=SESSION, fields={"title": "t", "path": "/n"}),
        "needs kind, summary",
    )
    expect_error(
        lambda: store.write_text("x", media_type="text/plain", session_id=SESSION, fields=fields(path="/n", summary="password: hunter2hunter2")),
        "credential",
    )
    expect_error(
        lambda: store.write_text("x", media_type="application/pdf", session_id=SESSION, fields=fields(path="/n")),
        "media_type",
    )

    # Import sources: no folders, no oversize files, no library internals; desks are fine.
    expect_error(lambda: store.import_file(root, session_id=SESSION, fields=fields(path="/n")), "is a folder")
    big = root / "big.txt"
    big.write_bytes(b"x" * 4096)
    expect_error(lambda: store.import_file(big, session_id=SESSION, fields=fields(path="/n")), "limit")
    expect_error(
        lambda: store.import_file(folder / "v1.md", session_id=SESSION, fields=fields(path="/n")),
        "already inside the library",
    )
    desk = data / "desk" / "runtime_subagent_1"
    desk.mkdir(parents=True)
    (desk / "notes.txt").write_text("desk notes about the Acme interview", encoding="utf-8")
    from_desk = store.import_file(
        desk / "notes.txt",
        session_id=SESSION,
        fields=fields(title="Interview notes", path="/career/notes/acme", kind="note", summary="Notes."),
    )
    assert store.get(from_desk["doc_id"])["versions"][0]["source"]["kind"] == "agent_written"
    link = root / "link.md"
    try:
        link.symlink_to(resume)
    except (OSError, NotImplementedError):
        pass
    else:
        expect_error(lambda: store.import_file(link, session_id=SESSION, fields=fields(path="/n")), "symbolic link")

    # Reads are windowed; a file without text says so.
    window = store.read(base_id, offset=2, limit=4, session_id=SESSION)
    assert window["text"] == "Jane" and window["next_offset"] == 6
    expect_error(lambda: store.read(base_id, rendition="pdf"), "no extracted text")
    assert store.get(base_id).get("last_accessed_at")

    # Checkout and export copy out, never overwrite, never write into the library.
    checked = store.checkout(base_id, desk)
    assert Path(checked["path"]).name == f"{base_id}-v2.md"
    assert Path(store.checkout(base_id, desk)["path"]).name == f"{base_id}-v2-1.md"
    exports = root / "workspace" / "xlibrary_exports"
    first = Path(store.export(base_id, exports)["path"])
    second_copy = Path(store.export(base_id, exports)["path"])
    assert first.name == "base-resume.md" and second_copy.name == "base-resume-1.md"
    assert Path(store.export(base_id, exports, rendition="pdf")["path"]).suffix == ".pdf"
    named = Path(store.export(base_id, root / "workspace" / "jane.md", version=1)["path"])
    assert named.name == "jane.md" and "Senior" in named.read_text(encoding="utf-8")
    expect_error(lambda: store.export(base_id, data / "docs"), "inside the library")

    # Moves, archive, trash, restore, purge.
    moved = store.update(base_id, {"path": "/career/resumes/base-2026", "tags": ["career", "base"]}, session_id=SESSION)
    assert moved["document"]["path"] == "/career/resumes/base-2026"
    assert store.update(base_id, {"status": "archived"}, session_id=SESSION)["document"]["status"] == "archived"
    trashed = store.remove(tailored_id, session_id=SESSION)
    assert trashed["status"] == "trashed"
    assert (data / "trash" / tailored_id / "meta.json").exists()
    assert not (data / "docs" / tailored_id).exists()
    expect_error(lambda: store.update(tailored_id, {"title": "x"}, session_id=SESSION), "in the trash")
    reused = store.write_text(
        "placeholder", media_type="text/plain", session_id=SESSION,
        fields=fields(title="Placeholder", path="/career/resumes/acme-2026", summary="Takes the freed path."),
    )
    expect_error(lambda: store.update(tailored_id, {"status": "active"}, session_id=SESSION), "already")
    store.update(reused["doc_id"], {"path": "/scratch/placeholder"}, session_id=SESSION)
    restored = store.update(tailored_id, {"status": "active"}, session_id=SESSION)
    assert restored["restored"] and (data / "docs" / tailored_id).exists()
    store.remove(tailored_id, session_id=SESSION)
    expect_error(lambda: store.purge([base_id], session_id=SESSION), "Only trashed")
    store.remove(base_id, session_id=SESSION)
    purged = store.purge([base_id], session_id=SESSION)
    assert purged["purged"][0]["doc_id"] == base_id
    assert not (data / "trash" / base_id).exists()
    assert store.get(copy["doc_id"])["relations"] == []
    expect_error(lambda: store.get(base_id), "No document")

    # Integrity check: size, hash, missing, unlisted; flags are kept, never re-recorded.
    notes_id = from_desk["doc_id"]
    notes_folder = data / "docs" / notes_id
    clean = store.verify(mode="hash", session_id=SESSION)
    assert clean["findings"] == [] and clean["files_checked"] >= 2
    original = (notes_folder / "v1.txt").read_bytes()
    (notes_folder / "v1.txt").write_bytes(original.upper())  # same size, new bytes
    assert store.verify(doc_id=notes_id, mode="size")["findings"] == []
    hashed = store.verify(doc_id=notes_id, mode="hash", session_id=SESSION)
    assert [item["problem"] for item in hashed["findings"]] == ["modified"]
    assert store.get(notes_id)["versions"][0]["integrity"] == "modified"
    assert store.get(notes_id)["versions"][0]["sha256"] == json.loads(
        (notes_folder / "meta.json").read_text(encoding="utf-8")
    )["versions"][0]["sha256"]
    (notes_folder / "v1.txt").write_bytes(original)
    restored_check = store.verify(doc_id=notes_id, mode="hash", session_id=SESSION)
    assert restored_check["findings"] == [] and restored_check["flags_cleared"]
    assert "integrity" not in store.get(notes_id)["versions"][0]
    (notes_folder / "stray.bin").write_bytes(b"?")
    (notes_folder / "v1.txt").unlink()
    problems = {item["problem"] for item in store.verify(path_prefix="/career/notes", session_id=SESSION)["findings"]}
    assert problems == {"missing", "unlisted"}
    store.update(notes_id, {"clear_integrity": [1]}, session_id=SESSION)
    assert "integrity" not in store.get(notes_id)["versions"][0]
    (notes_folder / "v1.txt").write_bytes(original)
    store.stop()
    assert not (data / "library.lock").exists()

    # Recovery: staging leftovers, orphan files, meta-less folders, stale catalog.
    (data / "staging" / "stage_crashed").mkdir()
    (data / "staging" / "stage_crashed" / "payload.md").write_text("x", encoding="utf-8")
    (data / "docs" / "doc_bbbbbbbbbbbb").mkdir()
    (data / "docs" / "doc_bbbbbbbbbbbb" / "v1.md").write_text("half-published", encoding="utf-8")
    (data / "catalog.json").unlink()
    reopened = LibraryStore(data, {})
    reopened.start()
    assert list((data / "staging").iterdir()) == []
    assert not (data / "docs" / "doc_bbbbbbbbbbbb").exists()
    assert not (notes_folder / "stray.bin").exists()
    orphans = {item.name.split("-")[0] for item in (data / "trash" / "orphans").iterdir()}
    assert {"doc_bbbbbbbbbbbb", f"{notes_id}__stray.bin"} <= orphans, orphans
    catalog = json.loads((data / "catalog.json").read_text(encoding="utf-8"))
    assert notes_id in catalog["documents"] and tailored_id in catalog["documents"]
    assert catalog["documents"][tailored_id]["status"] == "trashed"
    assert reopened.stats()["trashed"] == 1
    assert reopened.library_id == manifest["library_id"]

    # Write lease: another live process holds it -> writes refused, reads and verify work.
    (data / "library.lock").write_text(
        json.dumps({"pid": os.getppid(), "session_id": "other"}), encoding="utf-8"
    )
    expect_error(lambda: reopened.update(notes_id, {"title": "x"}, session_id=SESSION), "another AIIX process")
    assert reopened.search("interview")[0]["doc_id"] == notes_id
    reopened.read(notes_id)
    (notes_folder / "v1.txt").write_bytes(b"short")
    locked = reopened.verify(doc_id=notes_id)
    assert locked["findings"] and locked["flags_saved"] is False
    assert "integrity" not in json.loads((notes_folder / "meta.json").read_text(encoding="utf-8"))["versions"][0]
    reopened.stop()
    assert (data / "library.lock").exists()  # not ours to release

    # A dead holder's lease is stale and taken over by the next write.
    (data / "library.lock").write_text(json.dumps({"pid": 2_000_000_000, "session_id": "gone"}), encoding="utf-8")
    third = LibraryStore(data, {})
    third.start()
    third.update(notes_id, {"title": "Interview notes (Acme)"}, session_id=SESSION)
    assert json.loads((data / "library.lock").read_text(encoding="utf-8"))["pid"] == os.getpid()
    third.stop()


def check_settings(root: Path) -> None:
    expect_error(lambda: LibraryStore(root / "s", {"max_file_bytes": 0}), "at least 1")
    expect_error(lambda: LibraryStore(root / "s", {"export_dir": "../out"}), "relative")
    elsewhere = root / "synced-library"
    moved = LibraryStore(root / "module-data", {"root": str(elsewhere)})
    moved.start()
    assert (elsewhere / "library.json").exists()
    assert moved.desk_root == (root / "module-data" / "desk").resolve()
    moved.stop()


def check_unknown_formats(root: Path) -> None:
    """An unknown format is filed byte for byte, with its extension, and no text."""

    store = LibraryStore(root / "lib", {})
    store.start()
    exports = root / "out"
    cases = [
        ("drawing.DWG", ".dwg"),
        ("archive.backup_old", ".backup_old"),
        ("model.v2-final", ".v2-final"),
        ("odd.we!rd", ".bin"),
        ("noext", ".bin"),
        ("long.abcdefghijklmnopq", ".bin"),
    ]
    for index, (name, suffix) in enumerate(cases):
        source = root / name
        source.write_bytes(b"\x00\x9f binary payload " + bytes([index]))
        filed = store.import_file(
            source,
            session_id=SESSION,
            fields=fields(
                title=f"Unknown {index}",
                path=f"/misc/unknown-{index}",
                kind="file",
                summary="Content unknown; filed as the user asked.",
                sensitivity="confidential",
            ),
        )
        assert filed["status"] == "created", filed
        assert filed["file"] == f"v1{suffix}", (name, filed["file"])
        assert filed["text_extracted"] is False and filed["text_note"] == "unsupported_format"
        document = store.get(filed["doc_id"])
        assert document["versions"][0]["source"]["original_name"] == name
        assert document["versions"][0]["media_type"] == "application/octet-stream"
        expect_error(lambda: store.read(filed["doc_id"]), "no extracted text")
        exported = store.export(filed["doc_id"], exports)
        assert Path(exported["path"]).suffix == suffix
        assert Path(exported["path"]).read_bytes() == source.read_bytes()
    store.stop()


def main() -> int:
    check_paths()
    with tempfile.TemporaryDirectory() as temp_dir:
        check_store(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        check_settings(Path(temp_dir))
    with tempfile.TemporaryDirectory() as temp_dir:
        check_unknown_formats(Path(temp_dir))
    print("xlibrary store layout, versions, dedup, trash, recovery, lease, verify, unknown formats: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
