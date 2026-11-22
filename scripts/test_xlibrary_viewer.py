"""Exercise /debug.xlibrary.show and the read-only library view behind it.

The view must report documents, versions, files and their text and integrity,
folders, desks, library memory, the write lease, staging and orphan leftovers, and
which extractors and embedding cache exist -- all without starting a store or
creating anything. End to end, the command serves it through the shared loopback
viewer and follows library changes.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from aiix.modules.installer import ModuleInstaller  # noqa: E402
from aiix_interface import InMemorySecretStore, InterfaceConfig  # noqa: E402
from aiix_interface.viewers import build_xlibrary_view  # noqa: E402
from inproc_harness import InProcApp  # noqa: E402
from modules.xlibrary.memory import LibraryMemory  # noqa: E402
from modules.xlibrary.store import LibraryStore  # noqa: E402
from modules.xlibrary.view import build_library_view  # noqa: E402

SESSION = "sess_viewer"


def _get(url: str, path_and_query: str):
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    try:
        connection.request("GET", path_and_query)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _fields(title, path, **extra):
    return {"title": title, "path": path, "kind": "note", "summary": f"About {title}.", **extra}


def check_disabled_and_empty(root: Path) -> None:
    workspace = root / "off"
    ModuleInstaller(workspace).disable("xlibrary")
    view = build_xlibrary_view(workspace)
    assert view["enabled"] is False and "aiix-module enable xlibrary" in view["hint"]

    data = root / "never_started"
    view = build_library_view(data, {})
    assert view["exists"] is False and view["documents"] == [] and view["lease"] is None
    assert not data.exists(), "reading must not create the library"
    assert view["capabilities"]["embedding"]["provider"] == ""
    print("view: disabled module and missing library, nothing created: ok")


def check_populated(root: Path) -> None:
    data = root / "lib"
    settings = {"memory": {"lessons": {"capacity": 7}}, "embedding": {"provider": "fake"}}
    store = LibraryStore(data, settings)
    store.start()
    source = root / "a.md"
    source.write_text("Alpha text.", encoding="utf-8")
    alpha = store.import_file(source, session_id=SESSION, fields=_fields("Alpha", "/work/projects/alpha"))
    source.write_text("Alpha text, second draft.", encoding="utf-8")
    store.import_file(source, session_id=SESSION, fields={}, doc_id=alpha["doc_id"])
    binary = root / "b.bin"
    binary.write_bytes(b"\x00\x01\x02")
    beta = store.import_file(binary, session_id=SESSION, fields=_fields(
        "Beta", "/work/beta", sensitivity="confidential"))
    gamma = store.import_file(root / "a.md", session_id=SESSION, fields=_fields(
        "Gamma", "/home/gamma"), allow_duplicate=True)
    store.remove(gamma["doc_id"], session_id=SESSION)
    memory = LibraryMemory(store, settings)
    memory.note("conventions", {"rule": "Projects go under /work/projects"}, session_id=SESSION)
    desk = store.desk_root / "runtime_subagent_view"
    desk.mkdir(parents=True)
    (desk / "owner.json").write_text(json.dumps({"pid": os.getpid(), "runtime_id": desk.name}), encoding="utf-8")
    (desk / "draft.md").write_text("draft", encoding="utf-8")
    (data / "staging" / "leftover").mkdir()
    # Break one file on disk so the view shows it missing.
    beta_file = data / "docs" / beta["doc_id"] / beta["file"]
    beta_file.unlink()

    view = build_library_view(data, settings)
    assert view["exists"] and view["library_id"].startswith("lib_") and view["error"] is None
    assert view["lease"]["pid"] == os.getpid() and view["lease"]["alive"] is True
    assert view["counts"] == {"documents": 2, "active": 2, "archived": 0, "trashed": 1}, view["counts"]
    paths = [item["path"] for item in view["documents"]]
    assert paths == ["/work/beta", "/work/projects/alpha", "/home/gamma"], paths  # trashed last
    folders = {item["path"]: item["documents"] for item in view["folders"]}
    assert folders == {"/work": 2, "/work/projects": 1}, folders
    doc = view["documents"][1]
    assert [item["version"] for item in doc["versions"]] == [2, 1] and doc["versions"][0]["current"]
    first_file = doc["versions"][0]["files"][0]
    assert first_file["text"] is True and first_file["present"] is True and not first_file["rendition"]
    beta_view = view["documents"][0]
    assert beta_view["sensitivity"] == "confidential"
    assert beta_view["versions"][0]["files"][0]["text"] is False
    assert beta_view["versions"][0]["files"][0]["present"] is False
    assert view["documents"][2]["status"] == "trashed"
    assert view["desks"][0]["runtime_id"] == desk.name and view["desks"][0]["files"] == 1
    assert view["desks"][0]["process_alive"] is True
    assert view["staging"] == 1
    memory_view = {item["name"]: item for item in view["memory"]}
    assert memory_view["conventions"]["items"][0]["rule"] == "Projects go under /work/projects"
    assert memory_view["lessons"]["capacity"] == 7
    assert view["capabilities"]["embedding"] == {"provider": "fake", "model_id": None, "vectors": 0}
    assert set(view["capabilities"]) == {"pdf", "docx", "ocr", "embedding"}

    # A stale catalog is reported, not trusted silently.
    (data / "catalog.json").unlink()
    assert any("catalog.json is missing" in item for item in build_library_view(data, settings)["warnings"])
    (data / "catalog.json").write_text("[]", encoding="utf-8")
    assert build_library_view(data, settings)["error"] == "catalog.json is not a library catalog."
    store.stop()
    print("view: documents, versions, files, folders, desks, memory, lease, warnings: ok")


def check_command_end_to_end() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        os.environ["AIIX_HOME"] = temp_dir
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("ANTHROPIC_API_KEY", None)
        ModuleInstaller(Path(temp_dir)).enable("xlibrary")
        app = InProcApp(InterfaceConfig.load(), secret_store=InMemorySecretStore())
        opened: list[str] = []
        app.protocol._browser_opener = lambda url: opened.append(url) or True  # noqa: SLF001
        original_cwd = Path.cwd()
        os.chdir(temp_dir)
        try:
            app.start()
        finally:
            os.chdir(original_cwd)
        try:
            manager = app.context.module_manager
            assert "xlibrary" in manager.enabled_ids
            store = manager._loaded["xlibrary"].instance.store  # noqa: SLF001

            payload = app.protocol.handle_input("/debug.xlibrary.show").to_dict()
            assert payload["status"]["ok"], payload
            assert payload["status"]["code"] == "XLIBRARY_VIEWER_STARTED"
            url = payload["data"]["url"]
            assert opened == [url] and url in payload["message"]["text"]
            token = urlsplit(url).query.removeprefix("t=")
            status, page = _get(url, f"/?t={token}")
            assert status == 200 and b"AIIX library" in page
            assert _get(url, "/api/snapshot")[0] == 403

            snapshot = json.loads(_get(url, f"/api/snapshot?t={token}&force=1")[1])
            assert snapshot["enabled"] is True and snapshot["error"] is None, snapshot
            assert snapshot["exists"] is True and snapshot["documents"] == []

            note = Path(temp_dir) / "note.md"
            note.write_text("Viewer note.", encoding="utf-8")
            store.import_file(note, session_id=app.client.session_id, fields=_fields("Note", "/notes/one"))
            refreshed = json.loads(
                _get(url, f"/api/snapshot?t={token}&force=1&since={snapshot['revision']}")[1]
            )
            assert refreshed["revision"] != snapshot["revision"]
            assert [item["title"] for item in refreshed["documents"]] == ["Note"]

            stopped = app.protocol.handle_input("/debug.xlibrary.stop").to_dict()
            assert stopped["status"]["code"] == "XLIBRARY_VIEWER_STOPPED"
            assert stopped["data"]["stopped"] is True
            again = app.protocol.handle_input("/debug.xlibrary.stop").to_dict()
            assert again["data"]["stopped"] is False
        finally:
            app.protocol.stop_viewers()
            app.stop()
    print("debug.xlibrary.show end to end: ok")


def main() -> int:
    old_home = os.environ.get("AIIX_HOME")
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            check_disabled_and_empty(root)
            check_populated(root)
        check_command_end_to_end()
    finally:
        if old_home is None:
            os.environ.pop("AIIX_HOME", None)
        else:
            os.environ["AIIX_HOME"] = old_home
    print("xlibrary viewer checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
