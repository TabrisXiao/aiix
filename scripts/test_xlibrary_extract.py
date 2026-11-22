"""Exercise xlibrary text extraction: PDF/DOCX/OCR extras, notes, bounds, reports.

The default run uses stand-in `pypdf`, `docx`, `pytesseract`, and `PIL` modules,
so it needs no optional package. When the real `aiix[xlibrary]` libraries are
installed, it also extracts a real PDF and DOCX (and OCRs an image when the
tesseract program is installed too).
"""

from __future__ import annotations

import sys
import tempfile
import time
import types
from contextlib import contextmanager
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from modules.xlibrary import extract  # noqa: E402
from modules.xlibrary.extract import (  # noqa: E402
    DOCX_MEDIA,
    PDF_MEDIA,
    OcrSettings,
    extract_text,
    media_type_for,
    ocr_status,
)
from modules.xlibrary.store import LibraryStore  # noqa: E402

SESSION = "sess_extract_test"


@contextmanager
def fake_modules(**modules):
    """Install stand-in modules (or None to hide a real one) for the block."""

    saved = {name: sys.modules.get(name, _MISSING) for name in modules}
    try:
        for name, module in modules.items():
            sys.modules[name] = module  # None makes `import name` raise ImportError
        yield
    finally:
        for name, module in saved.items():
            if module is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


_MISSING = object()


class FakePage:
    def __init__(self, text: str, delay: float = 0.0, images=()) -> None:
        self.text = text
        self.delay = delay
        self.images = [types.SimpleNamespace(image=item) for item in images]

    def extract_text(self) -> str:
        if self.delay:
            time.sleep(self.delay)
        return self.text


def fake_pypdf(pages, *, encrypted: bool = False, password_ok: bool = False):
    module = types.ModuleType("pypdf")

    class PdfReader:
        def __init__(self, path: str, strict: bool = True) -> None:
            assert Path(path).exists() and strict is False
            self.is_encrypted = encrypted
            self.pages = list(pages)

        def decrypt(self, password: str) -> int:
            assert password == ""
            return 1 if password_ok else 0

    module.PdfReader = PdfReader
    return module


def fake_docx(paragraphs, tables=()):
    module = types.ModuleType("docx")

    def cell(text):
        return types.SimpleNamespace(text=text)

    def Document(path: str):
        assert Path(path).exists()
        return types.SimpleNamespace(
            paragraphs=[types.SimpleNamespace(text=text) for text in paragraphs],
            tables=[
                types.SimpleNamespace(
                    rows=[types.SimpleNamespace(cells=[cell(c) for c in row]) for row in table]
                )
                for table in tables
            ],
        )

    module.Document = Document
    return module


def check_media_types() -> None:
    assert media_type_for(Path("a.PDF")) == PDF_MEDIA
    assert media_type_for(Path("a.docx")) == DOCX_MEDIA
    assert media_type_for(Path("a.md")) == "text/markdown"
    assert media_type_for(Path("a.unknownext")) == "application/octet-stream"
    print("media types: ok")


def check_pdf(root: Path) -> None:
    pdf = root / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4 stand-in")

    with fake_modules(pypdf=None):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30)
    assert result.text is None and result.note == "no_extractor", result
    assert "aiix[xlibrary]" in result.detail

    with fake_modules(pypdf=fake_pypdf([FakePage("Quarterly report"), FakePage("Revenue grew.")])):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30)
    assert result.text == "Quarterly report\nRevenue grew." and result.note == "", result
    assert result.report() == {}

    with fake_modules(pypdf=fake_pypdf([FakePage("x" * 600), FakePage("never read")])):
        result = extract_text(pdf, PDF_MEDIA, 500, 30)
    assert result.text == "x" * 500 and result.note == "truncated", result

    with fake_modules(pypdf=fake_pypdf([FakePage(""), FakePage("  ")])):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30)
    assert result.text is None and result.note == "no_text" and "OCR" in result.detail

    with fake_modules(pypdf=fake_pypdf([FakePage("secret")], encrypted=True)):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30)
    assert result.text is None and result.note == "encrypted", result

    with fake_modules(pypdf=fake_pypdf([FakePage("open")], encrypted=True, password_ok=True)):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30)
    assert result.text == "open" and result.note == "", result

    slow = [FakePage("page one", delay=0.6), FakePage("page two"), FakePage("page three")]
    with fake_modules(pypdf=fake_pypdf(slow)):
        result = extract_text(pdf, PDF_MEDIA, 1000, 0.5)
    assert result.text == "page one" and result.note == "timed_out", result
    assert result.detail == "read 1 of 3 pages"

    broken = types.ModuleType("pypdf")

    def explode(path, strict=True):
        raise ValueError("bad xref table")

    broken.PdfReader = explode
    with fake_modules(pypdf=broken):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30)
    assert result.text is None and result.note == "failed" and "bad xref" in result.detail
    print("pdf: extractor missing, pages, truncation, scans, encryption, timeout, errors: ok")


def check_docx(root: Path) -> None:
    doc = root / "letter.docx"
    doc.write_bytes(b"PK stand-in")

    with fake_modules(docx=None):
        result = extract_text(doc, DOCX_MEDIA, 1000, 30)
    assert result.text is None and result.note == "no_extractor" and "python-docx" in result.detail

    module = fake_docx(
        ["Dear Jane,", "", "Your offer is attached."],
        tables=[[["Role", "Salary"], ["Engineer", "100k"]]],
    )
    with fake_modules(docx=module):
        result = extract_text(doc, DOCX_MEDIA, 1000, 30)
    assert result.text == (
        "Dear Jane,\n\nYour offer is attached.\nRole | Salary\nEngineer | 100k"
    ), result
    print("docx: extractor missing, paragraphs and tables: ok")


def check_other_formats(root: Path) -> None:
    image = root / "scan.png"
    image.write_bytes(b"\x89PNG")
    result = extract_text(image, "image/png", 1000, 30)
    assert result.text is None and result.note == "no_extractor" and "turned off" in result.detail
    archive = root / "data.bin"
    archive.write_bytes(b"\x00\x01")
    result = extract_text(archive, "application/octet-stream", 1000, 30)
    assert result.text is None and result.note == "unsupported_format"
    empty = root / "empty.txt"
    empty.write_text("   \n", encoding="utf-8")
    result = extract_text(empty, "text/plain", 1000, 30)
    assert result.text is None and result.note == "no_text"
    note = root / "note.md"
    note.write_bytes(b"# Hi\r\nthere")
    result = extract_text(note, "text/markdown", 1000, 30)
    assert result.text == "# Hi\nthere" and result.note == ""
    print("plain text, empty, and unsupported formats: ok")


def fake_ocr(texts):
    """Stand-in pytesseract and PIL: each OCR call returns the next text."""

    calls = []
    queue = list(texts)
    tesseract = types.ModuleType("pytesseract")
    tesseract.pytesseract = types.SimpleNamespace(tesseract_cmd="tesseract")

    def image_to_string(image, lang="eng", timeout=0):
        calls.append({"image": image, "lang": lang, "timeout": timeout})
        return queue.pop(0) if queue else ""

    tesseract.image_to_string = image_to_string
    pil = types.ModuleType("PIL")
    image_module = types.ModuleType("PIL.Image")

    class Opened:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    image_module.open = lambda path: Opened(path)
    pil.Image = image_module
    return {"pytesseract": tesseract, "PIL": pil, "PIL.Image": image_module}, calls


def check_ocr(root: Path) -> None:
    fake_tesseract = sys.executable  # any existing file stands in for the program
    on = OcrSettings(enabled=True, languages="eng+deu", tesseract_cmd=fake_tesseract)
    for bad in ({"enabled": "yes"}, {"languages": "eng; rm"}, []):
        try:
            OcrSettings.from_dict(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{bad} should be refused")
    assert OcrSettings.from_dict(None).enabled is True

    with fake_modules(pytesseract=None):
        assert ocr_status(on) == (False, extract.OCR_HINT)
    modules, calls = fake_ocr([])
    with fake_modules(**modules):
        missing = OcrSettings(enabled=True, tesseract_cmd=str(root / "no-tesseract.exe"))
        available, reason = ocr_status(missing)
        assert not available and "tesseract program" in reason
        assert ocr_status(on) == (True, "")

    image = root / "receipt.png"
    image.write_bytes(b"\x89PNG stand-in")
    modules, calls = fake_ocr(["Receipt total 42.00"])
    with fake_modules(**modules):
        result = extract_text(image, "image/png", 1000, 30, on)
    assert result.text == "Receipt total 42.00" and result.note == "ocr", result
    assert calls[0]["lang"] == "eng+deu" and 1 <= calls[0]["timeout"] <= 30
    assert modules["pytesseract"].pytesseract.tesseract_cmd == fake_tesseract
    modules, calls = fake_ocr(["   "])
    with fake_modules(**modules):
        result = extract_text(image, "image/png", 1000, 30, on)
    assert result.text is None and result.note == "no_text"

    # A scanned PDF: no text layer, so each page's embedded images are OCR'd.
    pdf = root / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 scan")
    pages = [FakePage("", images=["img1"]), FakePage("", images=["img2", "img3"])]
    modules, calls = fake_ocr(["Page one text", "Page two", "continued"])
    with fake_modules(pypdf=fake_pypdf(pages), **modules):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30, on)
    assert result.text == "Page one text\nPage two\ncontinued" and result.note == "ocr", result
    assert [call["image"] for call in calls] == ["img1", "img2", "img3"]
    # A PDF with a text layer never reaches OCR.
    modules, calls = fake_ocr(["never"])
    with fake_modules(pypdf=fake_pypdf([FakePage("Real text", images=["img"])]), **modules):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30, on)
    assert result.text == "Real text" and result.note == "" and calls == []
    # OCR unavailable: the scan keeps the no_text note with the reason.
    with fake_modules(pypdf=fake_pypdf([FakePage("", images=["img"])]), pytesseract=None):
        result = extract_text(pdf, PDF_MEDIA, 1000, 30, on)
    assert result.text is None and result.note == "no_text" and "tesseract" in result.detail

    # The store passes its ocr settings through and reports the note.
    store = LibraryStore(
        root / "ocr_lib", {"ocr": {"enabled": True, "tesseract_cmd": fake_tesseract}}
    )
    store.start()
    assert store.ocr.tesseract_cmd == fake_tesseract
    modules, calls = fake_ocr(["Parking permit for zone B"])
    with fake_modules(**modules):
        filed = store.import_file(
            image,
            session_id=SESSION,
            fields={
                "title": "Parking permit",
                "path": "/home/permits/parking",
                "kind": "permit",
                "summary": "A photo of the parking permit.",
            },
        )
    assert filed["text_extracted"] is True and filed["text_note"] == "ocr", filed
    assert store.search("zone")[0]["doc_id"] == filed["doc_id"]
    try:
        LibraryStore(root / "bad_ocr", {"ocr": {"languages": "../x"}})
    except Exception as exc:  # noqa: BLE001
        assert "languages" in str(exc)
    else:
        raise AssertionError("bad OCR languages must be refused")
    print("ocr: settings, availability, images, scanned PDFs, store wiring: ok")


def check_store_reports(root: Path) -> None:
    store = LibraryStore(root / "lib", {"extract_timeout_seconds": 5})
    store.start()
    assert store.extract_timeout_seconds == 5
    pdf = root / "contract.pdf"
    pdf.write_bytes(b"%PDF-1.4 contract")
    fields = {
        "title": "Lease contract",
        "path": "/home/lease",
        "kind": "contract",
        "summary": "Apartment lease for 2026, signed in March.",
        "sensitivity": "confidential",
    }
    with fake_modules(pypdf=None):
        bare = store.import_file(pdf, session_id=SESSION, fields=fields)
    assert bare["status"] == "created" and bare["text_extracted"] is False
    assert bare["text_note"] == "no_extractor" and "aiix[xlibrary]" in bare["text_detail"]
    assert store.search("lease")[0]["doc_id"] == bare["doc_id"]

    rendition = root / "contract.docx"
    rendition.write_bytes(b"PK rendition")
    with fake_modules(docx=fake_docx(["The tenant pays rent monthly."])):
        added = store.import_file(
            rendition,
            session_id=SESSION,
            fields={},
            doc_id=bare["doc_id"],
            as_rendition=True,
            version=1,
        )
    assert added["status"] == "rendition_added", added
    assert added["text_extracted"] is True and "text_note" not in added

    text_pdf = root / "invoice.pdf"
    text_pdf.write_bytes(b"%PDF-1.4 invoice")
    with fake_modules(pypdf=fake_pypdf([FakePage("Invoice 42 for consulting services.")])):
        filed = store.import_file(
            text_pdf,
            session_id=SESSION,
            fields={**fields, "title": "Invoice 42", "path": "/work/invoices/42", "kind": "invoice",
                    "summary": "An invoice.", "sensitivity": "normal"},
        )
    assert filed["text_extracted"] is True and "text_note" not in filed
    assert "consulting" in store.read(filed["doc_id"])["text"]
    assert store.search("consulting")[0]["doc_id"] == filed["doc_id"]
    try:
        LibraryStore(root / "lib2", {"extract_timeout_seconds": 0})
    except Exception as exc:  # noqa: BLE001
        assert "extract_timeout_seconds" in str(exc)
    else:
        raise AssertionError("a zero extraction timeout must be refused")
    print("store: import reports text notes, renditions, search over PDF text: ok")


def check_real_libraries(root: Path) -> None:
    try:
        import docx  # type: ignore[import-not-found]
    except ImportError:
        print("real python-docx not installed: skipped")
    else:
        path = root / "real.docx"
        document = docx.Document()
        document.add_paragraph("Real Word paragraph.")
        table = document.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = "left"
        table.rows[0].cells[1].text = "right"
        document.save(str(path))
        result = extract_text(path, DOCX_MEDIA, 1000, 30)
        assert result.text == "Real Word paragraph.\nleft | right", result
        print("real python-docx: ok")
    try:
        import pypdf  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        print("real pypdf not installed: skipped")
        return
    real_ocr = OcrSettings()
    if ocr_status(real_ocr)[0]:
        from PIL import Image, ImageDraw  # type: ignore[import-not-found]

        picture = root / "real.png"
        canvas = Image.new("RGB", (600, 120), "white")
        ImageDraw.Draw(canvas).text((10, 40), "INVOICE 2026", fill="black")
        canvas = canvas.resize((1800, 360))
        canvas.save(picture)
        result = extract_text(picture, "image/png", 1000, 30, real_ocr)
        assert result.note in {"ocr", "no_text"}, result
        print(f"real tesseract: ok ({result.note})")
    else:
        print(f"real OCR not available ({ocr_status(real_ocr)[1]}): skipped")
    path = root / "real.pdf"
    path.write_bytes(_minimal_pdf("Real PDF text"))
    result = extract_text(path, PDF_MEDIA, 1000, 30)
    assert result.text is not None and "Real PDF text" in result.text, result
    print("real pypdf: ok")


def _minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def main() -> int:
    assert extract.EXTRA_HINT == "install the aiix[xlibrary] extra"
    check_media_types()
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        check_pdf(root)
        check_docx(root)
        check_other_formats(root)
        check_ocr(root)
        check_store_reports(root)
        check_real_libraries(root)
    print("xlibrary extraction checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
