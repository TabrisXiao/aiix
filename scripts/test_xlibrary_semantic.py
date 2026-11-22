"""Exercise xlibrary phase-5 search and export: pluggable embeddings and zip bundles.

The embedder is a deterministic fake that maps a few synonyms onto shared axes,
so semantic matches can be told apart from lexical ones. No provider is installed
or called.
"""

from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aiix.modules import ModuleRegistrar, ToolConfirmationRequest  # noqa: E402
from aiix.runtime.tool_registry import ToolExecutionContext  # noqa: E402
from modules.xlibrary.embedding import (  # noqa: E402
    EmbeddingSettings,
    fuse,
    load_embedder,
)
from modules.xlibrary.model import LibraryError  # noqa: E402
from modules.xlibrary.store import LibraryStore  # noqa: E402
from modules.xlibrary.tools import LibraryTools  # noqa: E402

SESSION = "sess_semantic"
# Words on the same axis mean the same thing to the fake model.
AXES = {
    "car": 0, "automobile": 0, "vehicle": 0,
    "doctor": 1, "physician": 1, "medical": 1,
    "money": 2, "salary": 2, "pay": 2,
    "garden": 3, "plant": 3,
}


class FakeEmbedder:
    def __init__(self, model_id: str = "fake-axes-1") -> None:
        self.model_id = model_id
        self.calls: list[list[str]] = []
        self.fail = False

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("provider is down")
        vectors = []
        for text in texts:
            vector = [0.0] * 5
            for word in text.casefold().replace("\n", " ").split():
                axis = AXES.get(word.strip(".,:"))
                if axis is not None:
                    vector[axis] += 1.0
            vector[4] = 0.05  # every text is a little similar, never zero
            vectors.append(vector)
        return vectors


def fields(title, path, summary, **extra):
    return {"title": title, "path": path, "kind": "note", "summary": summary, **extra}


def file_doc(store: LibraryStore, root: Path, name: str, text: str, meta: dict) -> str:
    source = root / name
    source.write_text(text, encoding="utf-8")
    return store.import_file(source, session_id=SESSION, fields=meta)["doc_id"]


def check_settings() -> None:
    defaults = EmbeddingSettings.from_dict(None)
    assert defaults.provider == "" and defaults.include_confidential is False
    assert load_embedder(defaults) is None
    for bad, fragment in (
        ({"batch_size": 0}, "batch_size"),
        ({"min_similarity": 2}, "min_similarity"),
        ({"options": []}, "options"),
        ({"include_confidential": "yes"}, "include_confidential"),
    ):
        try:
            EmbeddingSettings.from_dict(bad)
        except ValueError as exc:
            assert fragment in str(exc), (bad, exc)
        else:
            raise AssertionError(f"{bad} should be refused")
    try:
        load_embedder(EmbeddingSettings(provider="no-such-provider"))
    except ValueError as exc:
        assert "aiix.xlibrary.embedders" in str(exc)
    else:
        raise AssertionError("an unknown provider must be refused")
    from modules.xlibrary import embedding as embedding_module

    class FakeEntryPoint:
        name = "fake"

        def load(self):
            return lambda options: FakeEmbedder(options.get("model", "fake-axes-1"))

    original = embedding_module.metadata.entry_points
    embedding_module.metadata.entry_points = lambda group: [FakeEntryPoint()] if group == "aiix.xlibrary.embedders" else []
    try:
        loaded = load_embedder(EmbeddingSettings.from_dict({"provider": "fake", "options": {"model": "m1"}}))
        assert isinstance(loaded, FakeEmbedder) and loaded.model_id == "m1"
        with tempfile.TemporaryDirectory() as temp_dir:
            wired = LibraryStore(Path(temp_dir), {"embedding": {"provider": "fake"}})
            wired.start()
            assert wired.semantic_status()["model_id"] == "fake-axes-1"
            broken = LibraryStore(Path(temp_dir) / "b", {"embedding": {"provider": "missing"}})
            broken.start()
            reason = broken.search_report("x")["semantic"]["reason"]
            assert "failed to load" in reason and "missing" in reason, reason
    finally:
        embedding_module.metadata.entry_points = original
    scores = fuse([["a", "b"], ["b", "c"]])
    assert max(scores, key=scores.get) == "b"
    print("embedding settings, provider lookup, rank fusion: ok")


def check_semantic_search(root: Path) -> None:
    data = root / "lib"
    store = LibraryStore(data, {"embedding": {"min_similarity": 0.5, "batch_size": 2}})
    store.start()
    car = file_doc(store, root, "car.md", "Bought an automobile in May.", fields(
        "Purchase receipt", "/home/purchases/auto", "Receipt for a new automobile."))
    doctor = file_doc(store, root, "doc.md", "Visit with the physician.", fields(
        "Checkup notes", "/health/checkups/2026", "Notes from a physician visit.",
        sensitivity="confidential"))
    garden = file_doc(store, root, "garden.md", "Plant tomatoes in spring.", fields(
        "Garden plan", "/home/garden", "Which plant goes where."))

    # Without an embedder search is lexical and says why.
    report = store.search_report("vehicle")
    assert report["hits"] == [] and report["semantic"]["used"] is False
    assert "no embedding provider" in report["semantic"]["reason"]
    assert store.search("automobile")[0]["doc_id"] == car

    embedder = FakeEmbedder()
    store.set_embedder(embedder)
    report = store.search_report("vehicle")
    semantic = report["semantic"]
    assert semantic["used"] is True and semantic["model_id"] == "fake-axes-1"
    assert semantic["embedded_now"] == 2 and semantic["skipped_confidential"] == 1, semantic
    assert [hit["doc_id"] for hit in report["hits"]] == [car], report
    assert report["hits"][0]["match"] == "semantic" and report["hits"][0]["similarity"] > 0.9
    # Batches of two: the query, then the two eligible documents in one batch.
    assert [len(call) for call in embedder.calls] == [1, 2], embedder.calls
    # The confidential document was never sent to the embedder.
    assert not any("physician" in text for call in embedder.calls for text in call)
    assert not any(hit["doc_id"] == doctor for hit in store.search("medical"))

    # Lexical and semantic agreement ranks first and is marked both.
    report = store.search_report("automobile")
    assert report["hits"][0]["doc_id"] == car and report["hits"][0]["match"] == "both"
    assert report["semantic"]["embedded_now"] == 0  # cached

    # The cache persists and is reused; a changed document is re-embedded.
    vectors = json.loads((data / "vectors.json").read_text(encoding="utf-8"))
    assert vectors["model_id"] == "fake-axes-1" and set(vectors["vectors"]) == {car, garden}
    reopened = LibraryStore(data, {"embedding": {"min_similarity": 0.5}})
    reopened.start()
    again = FakeEmbedder()
    reopened.set_embedder(again)
    assert reopened.search_report("vehicle")["semantic"]["embedded_now"] == 0
    reopened.update(garden, {"summary": "Where to park the car."}, session_id=SESSION)
    changed = reopened.search_report("car")
    assert changed["semantic"]["embedded_now"] == 1, changed
    assert {hit["doc_id"] for hit in changed["hits"]} >= {car, garden}, changed

    # A new model drops the old cache.
    other = FakeEmbedder("fake-axes-2")
    reopened.set_embedder(other)
    assert reopened.search_report("vehicle")["semantic"]["embedded_now"] == 2

    # Confidential documents are embedded only when allowed.
    open_store = LibraryStore(data, {"embedding": {"include_confidential": True, "min_similarity": 0.5}})
    open_store.start()
    open_store.set_embedder(FakeEmbedder("fake-axes-3"))
    hits = open_store.search("medical")
    assert hits and hits[0]["doc_id"] == doctor and "excerpt" not in hits[0]

    # A failing embedder falls back to lexical search, never raises.
    embedder.fail = True
    store.set_embedder(embedder)
    report = store.search_report("automobile")
    assert report["semantic"]["used"] is False and "provider is down" in report["semantic"]["reason"]
    assert report["hits"][0]["doc_id"] == car and report["hits"][0]["match"] == "lexical"

    # A bad embedder is refused when attached; max_per_search bounds the work.
    try:
        store.set_embedder(object())
    except ValueError as exc:
        assert "model_id" in str(exc)
    else:
        raise AssertionError("an embedder without model_id must be refused")
    capped = LibraryStore(root / "capped", {"embedding": {"max_per_search": 1}})
    capped.start()
    for index in range(3):
        file_doc(capped, root, f"c{index}.md", f"car number {index}", fields(
            f"Car {index}", f"/cars/c{index}", "A car."))
    capped.set_embedder(FakeEmbedder())
    first = capped.search_report("vehicle")["semantic"]
    assert first["embedded_now"] == 1 and first["not_yet_embedded"] == 2, first
    print("semantic search: hybrid ranking, cache, model change, confidential, fallback, caps: ok")


def check_bundle(root: Path) -> None:
    store = LibraryStore(root / "bundle_lib", {"bundle_max_files": 3})
    store.start()
    resume = file_doc(store, root, "resume.md", "# Jane\nEngineer.", fields(
        "Base resume", "/career/resumes/base", "Jane's resume."))
    pdf = root / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 resume")
    store.import_file(pdf, session_id=SESSION, fields={}, doc_id=resume, as_rendition=True)
    letter = file_doc(store, root, "letter.md", "Dear Acme.", fields(
        "Cover letter", "/career/letters/acme", "Letter to Acme.", sensitivity="confidential"))
    other = file_doc(store, root, "plan.md", "Tomatoes.", fields("Garden plan", "/home/garden", "Plan."))
    trashed = file_doc(store, root, "old.md", "Old resume.", fields(
        "Old resume", "/career/resumes/old", "Outdated."))
    store.remove(trashed, session_id=SESSION)

    out = root / "exports"
    result = store.export_bundle("/career", out)
    assert result["documents"] == 2 and result["files"] == 2 and result["confidential"] == 1, result
    target = Path(result["path"])
    assert target.parent == out and target.name.startswith("career-") and target.suffix == ".zip"
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("manifest.json"))
        assert archive.read("career/resumes/base/base-resume.md") == (root / "resume.md").read_bytes()
    assert names == {
        "manifest.json",
        "career/resumes/base/base-resume.md",
        "career/letters/acme/cover-letter.md",
    }, names
    assert {item["doc_id"] for item in manifest["documents"]} == {resume, letter}
    assert manifest["path_prefix"] == "/career" and manifest["missing"] == []
    assert not list(out.glob("*.tmp"))

    with_renditions = store.export_bundle("/career/resumes", out, include_renditions=True)
    with zipfile.ZipFile(with_renditions["path"]) as archive:
        assert "career/resumes/base/base-resume.pdf" in archive.namelist()
    # Same name again never overwrites.
    second = store.export_bundle("/career", out)
    assert second["path"] != result["path"] and Path(result["path"]).exists()
    named = store.export_bundle("/", out / "everything.zip")
    assert Path(named["path"]).name == "everything.zip" and named["documents"] == 3

    for action, fragment in (
        (lambda: store.export_bundle("/nothing", out), "No live documents"),
        (lambda: store.export_bundle("/", out, include_renditions=True), "bundle limit"),
        (lambda: store.export_bundle("/career", store.root / "x"), "inside the library"),
    ):
        try:
            action()
        except LibraryError as exc:
            assert fragment in str(exc), (fragment, exc)
        else:
            raise AssertionError(fragment)

    # Through the tool: either doc_id or path_prefix, and the usual confirmation rule.
    registrar = ModuleRegistrar("xlibrary")
    LibraryTools(store).register(registrar)
    tools = {item.definition.name: item for item in registrar.contributions.tools}
    export = tools["xlibrary_export"]
    assert export.definition.input_schema.get("required", []) == []
    workspace = root / "session"
    workspace.mkdir()
    context = ToolExecutionContext(
        signature="sig_bundle", session_id=SESSION, workspace=str(workspace),
        session_workspace=str(workspace),
    )
    done = export.handler({"path_prefix": "/home"}, context)
    assert done.success, done.error
    assert Path(done.output["path"]).parent == workspace / store.export_dir
    both = export.handler({"path_prefix": "/home", "doc_id": other}, context)
    neither = export.handler({}, context)
    assert not both.success and not neither.success and "either doc_id" in both.error
    single = export.handler({"doc_id": other}, context)
    assert single.success and single.output["path"].endswith(".md")

    def confirm(arguments):
        return export.confirmation(
            ToolConfirmationRequest(
                tool_name="xlibrary_export",
                arguments=arguments,
                session_id=SESSION,
                session_workspace=str(workspace),
            )
        )

    assert confirm({"path_prefix": "/home"}) is None
    assert "outside the session workspace" in confirm(
        {"path_prefix": "/home", "destination": str(root / "elsewhere")}
    )

    # The search tool reports the semantic status.
    found = tools["xlibrary_search"].handler({"query": "garden", "limit": 5}, context)
    assert found.success and found.output["semantic"]["used"] is False
    assert found.output["hits"][0]["match"] == "lexical"
    print("bundle export: layout, manifest, renditions, limits, tool contract, confirmation: ok")


def main() -> int:
    check_settings()
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        check_semantic_search(root)
        check_bundle(root)
    print("xlibrary semantic search and bundle checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
