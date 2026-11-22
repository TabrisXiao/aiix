"""Bounded text extraction for search and `xlibrary_read`.

Plain-text formats are read directly. PDF and DOCX use the optional libraries of
the `aiix[xlibrary]` extra (`pypdf`, `python-docx`) when they are installed.
Images, and PDFs with no text layer (scans), are read by OCR when the extra's
`pytesseract` and `Pillow` and the separate `tesseract` program are all present.
Extraction is bounded by `max_chars` and by a wall-clock budget checked between
pages and paragraphs (and passed to tesseract as its timeout). A missing
extractor, an encrypted or image-only file, or a file that cannot be parsed yields
no text and a short `note` saying why; it never fails an import.
"""

from __future__ import annotations

import html
import mimetypes
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

TEXT_SUFFIXES = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".xml": "application/xml",
    ".log": "text/plain",
    ".rst": "text/x-rst",
    ".html": "text/html",
    ".htm": "text/html",
}
PDF_MEDIA = "application/pdf"
DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
EXTRA_HINT = "install the aiix[xlibrary] extra"
OCR_HINT = "OCR needs the aiix[xlibrary] extra and the tesseract program"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
# Bytes read from a plain-text file before decoding; well above any useful limit.
_MAX_TEXT_READ_BYTES = 16 * 1024 * 1024

NOTE_NO_EXTRACTOR = "no_extractor"
NOTE_UNSUPPORTED = "unsupported_format"
NOTE_ENCRYPTED = "encrypted"
NOTE_NO_TEXT = "no_text"
NOTE_FAILED = "failed"
NOTE_TRUNCATED = "truncated"
NOTE_TIMED_OUT = "timed_out"
NOTE_OCR = "ocr"


@dataclass(frozen=True)
class OcrSettings:
    """`ocr` settings: whether to try OCR, its languages, and the tesseract path."""

    enabled: bool = True
    languages: str = "eng"
    tesseract_cmd: str = ""

    @classmethod
    def from_dict(cls, raw: object) -> "OcrSettings":
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("xlibrary ocr settings must be an object.")
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("xlibrary ocr.enabled must be a boolean.")
        languages = str(raw.get("languages") or "eng").strip()
        if not re.fullmatch(r"[A-Za-z_]+(\+[A-Za-z_]+)*", languages):
            raise ValueError("xlibrary ocr.languages must look like 'eng' or 'eng+deu'.")
        return cls(enabled, languages, str(raw.get("tesseract_cmd") or "").strip())


def ocr_status(settings: OcrSettings) -> tuple[bool, str]:
    """Return whether OCR can run, and why not."""

    if not settings.enabled:
        return False, "OCR is turned off (ocr.enabled)"
    try:
        import pytesseract  # type: ignore[import-not-found]  # noqa: F401
        from PIL import Image  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return False, OCR_HINT
    command = settings.tesseract_cmd or shutil.which("tesseract")
    if not command or not (Path(command).is_file() or shutil.which(command)):
        return False, "the tesseract program is not installed (or set ocr.tesseract_cmd)"
    return True, ""


@dataclass(frozen=True)
class Extraction:
    """What extraction produced: the text (or None) and why it is missing or partial."""

    text: str | None
    note: str = ""
    detail: str = ""

    def report(self) -> dict[str, str]:
        """Import-result fields: empty for a complete extraction."""

        if not self.note:
            return {}
        report = {"text_note": self.note}
        if self.detail:
            report["text_detail"] = self.detail
        return report


class _Budget:
    def __init__(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds

    def spent(self) -> bool:
        return time.monotonic() >= self.deadline

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())


def _ocr_image(image, settings: OcrSettings, budget: "_Budget") -> str:
    import pytesseract  # type: ignore[import-not-found]

    if settings.tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
    return pytesseract.image_to_string(
        image, lang=settings.languages, timeout=max(1, int(budget.remaining()))
    )


def media_type_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in TEXT_SUFFIXES:
        return TEXT_SUFFIXES[suffix]
    if suffix == ".docx":
        return DOCX_MEDIA
    if suffix == ".pdf":
        return PDF_MEDIA
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def extract_text(
    path: Path,
    media_type: str,
    max_chars: int,
    timeout_seconds: float,
    ocr: OcrSettings | None = None,
) -> Extraction:
    """Return up to `max_chars` of the file's text within `timeout_seconds`.

    `ocr` None means no OCR is attempted.
    """

    suffix = path.suffix.lower()
    budget = _Budget(timeout_seconds)
    ocr = ocr or OcrSettings(enabled=False)
    try:
        if suffix in TEXT_SUFFIXES or media_type.startswith("text/"):
            text = _read_text(path)
            if suffix in {".html", ".htm"} or media_type == "text/html":
                text = _strip_html(text)
            result = Extraction(text)
        elif media_type == PDF_MEDIA or suffix == ".pdf":
            result = _read_pdf(path, max_chars, budget, ocr)
        elif suffix in IMAGE_SUFFIXES or media_type.startswith("image/"):
            result = _read_image(path, budget, ocr)
        elif media_type == DOCX_MEDIA or suffix == ".docx":
            result = _read_docx(path, max_chars, budget)
        else:
            return Extraction(None, NOTE_UNSUPPORTED, "no text extractor for this format")
    except Exception as exc:  # noqa: BLE001
        return Extraction(None, NOTE_FAILED, f"{type(exc).__name__}: {exc}"[:200])
    return _finish(result, max_chars)


def _finish(result: Extraction, max_chars: int) -> Extraction:
    if result.text is None:
        return result
    text = result.text.replace("\r\n", "\n").strip()
    if not text:
        if result.note:
            return Extraction(None, result.note, result.detail)
        return Extraction(None, NOTE_NO_TEXT, "the file has no extractable text")
    if len(text) > max_chars:
        return Extraction(text[:max_chars], NOTE_TRUNCATED, f"kept the first {max_chars} characters")
    return Extraction(text, result.note, result.detail)


def _read_text(path: Path) -> str:
    with path.open("rb") as handle:
        raw = handle.read(_MAX_TEXT_READ_BYTES)
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"[ \t]+", " ", html.unescape(text))


def _read_image(path: Path, budget: _Budget, ocr: OcrSettings) -> Extraction:
    available, reason = ocr_status(ocr)
    if not available:
        return Extraction(None, NOTE_NO_EXTRACTOR, f"image text: {reason}")
    from PIL import Image  # type: ignore[import-not-found]

    with Image.open(path) as image:
        text = _ocr_image(image, ocr, budget)
    if not text.strip():
        return Extraction(None, NOTE_NO_TEXT, "OCR found no text in the image")
    return Extraction(text, NOTE_OCR, "text read by OCR; it may contain recognition errors")


def _ocr_pdf(reader, max_chars: int, budget: _Budget, ocr: OcrSettings) -> Extraction:
    available, reason = ocr_status(ocr)
    if not available:
        return Extraction(None, NOTE_NO_TEXT, f"no text layer (a scan or images); {reason}")
    parts: list[str] = []
    total = 0
    pages = reader.pages
    for index, page in enumerate(pages):
        if budget.spent():
            return Extraction(
                "\n".join(parts), NOTE_TIMED_OUT, f"OCR read {index} of {len(pages)} pages"
            )
        for embedded in page.images:
            if budget.spent():
                break
            chunk = _ocr_image(embedded.image, ocr, budget)
            parts.append(chunk)
            total += len(chunk)
        if total > max_chars:
            break
    text = "\n".join(parts)
    if not text.strip():
        return Extraction(None, NOTE_NO_TEXT, "no text layer, and OCR found no text")
    return Extraction(text, NOTE_OCR, "text read by OCR; it may contain recognition errors")


def _read_pdf(path: Path, max_chars: int, budget: _Budget, ocr: OcrSettings) -> Extraction:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError:
        return Extraction(None, NOTE_NO_EXTRACTOR, f"PDF text needs pypdf: {EXTRA_HINT}")
    reader = PdfReader(str(path), strict=False)
    if reader.is_encrypted:
        try:
            unlocked = reader.decrypt("")
        except Exception:  # noqa: BLE001
            unlocked = 0
        if not unlocked:
            return Extraction(None, NOTE_ENCRYPTED, "the PDF is password-protected")
    pages = reader.pages
    total_pages = len(pages)
    parts: list[str] = []
    total = 0
    for index, page in enumerate(pages):
        if budget.spent():
            return Extraction(
                "\n".join(parts), NOTE_TIMED_OUT, f"read {index} of {total_pages} pages"
            )
        chunk = page.extract_text() or ""
        parts.append(chunk)
        total += len(chunk)
        if total > max_chars:
            break
    text = "\n".join(parts)
    if not text.strip():
        return _ocr_pdf(reader, max_chars, budget, ocr)
    return Extraction(text)


def _read_docx(path: Path, max_chars: int, budget: _Budget) -> Extraction:
    try:
        import docx  # type: ignore[import-not-found]
    except ImportError:
        return Extraction(None, NOTE_NO_EXTRACTOR, f"DOCX text needs python-docx: {EXTRA_HINT}")
    document = docx.Document(str(path))
    parts: list[str] = []
    total = 0
    blocks = [("paragraph", item) for item in document.paragraphs] + [
        ("table", item) for item in document.tables
    ]
    for index, (kind, block) in enumerate(blocks):
        if budget.spent():
            return Extraction(
                "\n".join(parts), NOTE_TIMED_OUT, f"read {index} of {len(blocks)} blocks"
            )
        if kind == "paragraph":
            line = block.text
        else:
            line = "\n".join(
                " | ".join(cell.text.strip() for cell in row.cells) for row in block.rows
            )
        parts.append(line)
        total += len(line) + 1
        if total > max_chars:
            break
    return Extraction("\n".join(parts))
