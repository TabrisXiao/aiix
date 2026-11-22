"""Exercise xlibrary search: scoring, stemming, prefixes, filters, excerpts, ordering."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from modules.xlibrary.search import stem, tokens  # noqa: E402
from modules.xlibrary.store import LibraryStore  # noqa: E402

SESSION = "sess_search_test"


def add(store: LibraryStore, text: str, **fields) -> str:
    return store.write_text(
        text, media_type="text/plain", session_id=SESSION, fields=fields
    )["doc_id"]


def ids(hits) -> list[str]:
    return [hit["doc_id"] for hit in hits]


def main() -> int:
    assert stem("reports") == "report" and stem("invoicing") == "invoic"
    assert stem("gas") == "gas"
    assert tokens("Q3-Report, 2025!") == ["q3", "report", "2025"]

    with tempfile.TemporaryDirectory() as temp_dir:
        store = LibraryStore(Path(temp_dir) / "lib", {})
        store.start()
        q3 = add(
            store,
            "Revenue grew 12% in the third quarter. Churn fell.",
            title="Q3 2025 report",
            path="/work/reports/2025/q3",
            kind="report",
            tags=["finance", "2025"],
            summary="Quarterly business report for Q3 2025.",
        )
        q2 = add(
            store,
            "Second quarter revenue was flat.",
            title="Q2 2025 report",
            path="/work/reports/2025/q2",
            kind="report",
            tags=["finance", "2025"],
            summary="Quarterly business report for Q2 2025.",
        )
        contract = add(
            store,
            "The contractor will deliver the quarterly report template.",
            title="Consulting contract",
            path="/work/contracts/acme",
            kind="contract",
            tags=["acme"],
            summary="Consulting agreement with Acme.",
            sensitivity="confidential",
        )
        resume = add(
            store,
            "Backend engineer. Python, Go, distributed systems.",
            title="Base resume",
            path="/career/resumes/base",
            kind="resume",
            tags=["career"],
            summary="Base resume.",
        )

        # Title outweighs body text; stemming joins report/reports.
        hits = store.search("reports")
        assert ids(hits)[:2] in ([q3, q2], [q2, q3]), hits
        assert contract in ids(hits) and ids(hits).index(contract) == 2
        assert resume not in ids(hits)

        # Specific words rank the right document first; excerpts show the match.
        third = store.search("third quarter revenue")
        assert ids(third)[0] == q3
        assert "third quarter" in third[0]["excerpt"]
        assert "summary" in third[0] and third[0]["score"] > 0

        # Prefix matching for partial words of three or more characters.
        assert ids(store.search("distrib")) == [resume]
        assert store.search("di") == []

        # Confidential documents never show text excerpts.
        hit = next(item for item in store.search("template") if item["doc_id"] == contract)
        assert "excerpt" not in hit and hit["sensitivity"] == "confidential"

        # Filters.
        assert ids(store.search("report", kind="contract")) == [contract]
        assert set(ids(store.search("", path_prefix="/work/reports"))) == {q3, q2}
        assert ids(store.search("", tags=["career"])) == [resume]
        assert set(ids(store.search("", tags=["finance", "2025"]))) == {q3, q2}
        assert ids(store.search("", path_prefix="/work/reports/2025/q3")) == [q3]
        assert store.search("", updated_after="2999-01-01") == []
        assert len(store.search("", updated_before="2999-01-01")) == 4

        # Empty query lists everything (most recent first); limit is honored.
        everything = store.search("")
        assert ids(everything)[0] == resume and len(everything) == 4
        assert len(store.search("", limit=2)) == 2

        # Archived ranks below active; trashed only when asked for.
        store.update(q3, {"status": "archived"}, session_id=SESSION)
        assert ids(store.search("q3 q2 2025 report"))[0] == q2
        store.remove(q2, session_id=SESSION)
        assert q2 not in ids(store.search("report"))
        assert ids(store.search("report", statuses=["trashed"])) == [q2]
        assert ids(store.search("report", statuses=["archived"])) == [q3]

        # Updates re-index: a renamed document is found by its new words.
        store.update(resume, {"title": "Staff engineer resume"}, session_id=SESSION)
        assert ids(store.search("staff")) == [resume]
        assert store.search("base resume")[0]["doc_id"] == resume  # path and summary still match

        # A fresh store rebuilds the same index from disk.
        store.stop()
        reopened = LibraryStore(Path(temp_dir) / "lib", {})
        reopened.start()
        assert ids(reopened.search("third quarter"))[0] == q3
        reopened.stop()
    print("xlibrary search scoring, stemming, prefixes, filters, excerpts: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
