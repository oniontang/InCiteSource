"""File type inference, image modes and progress labels."""

from __future__ import annotations

from pathlib import Path


IMAGE_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif",
}
TABLE_SUFFIXES = {".xlsx", ".xls", ".csv", ".tsv"}

# What the documents list can filter by. Kept coarse on purpose: the open
# Web/MCP filter is for "show me the tables", not for MIME taxonomy.
_DOC_TYPE_BY_SUFFIX = {
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".md": "md",
    ".markdown": "md",
    ".txt": "txt",
    ".xlsx": "xlsx",
    ".xls": "xlsx",
    ".csv": "csv",
    ".tsv": "csv",
    **{suffix: "image" for suffix in IMAGE_SUFFIXES},
}


def infer_doc_type(path: Path) -> str | None:
    """Derive ``documents.doc_type`` from the file when the caller omits it.

    The column used to stay NULL for every ingested document (the CLI's
    ``--type`` was the only writer), which made ``list_documents(doc_type=)``
    and the overview's type distribution useless.
    """
    return _DOC_TYPE_BY_SUFFIX.get(Path(path).suffix.lower())


IMAGE_MODES = ("structured", "text")


def normalize_image_mode(value: str | None) -> str:
    """Only two image modes exist; anything else means the old behaviour."""
    mode = (value or "").strip().lower()
    return mode if mode in IMAGE_MODES else "structured"


def guess_parse_plan(path: Path, image_mode: str = "structured") -> str:
    """The scheme shown while ingestion runs, before the real channel is known.

    ``parse_plan_label`` replaces it once parsing proves which channel ran.
    """
    suffix = path.suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return "OCR 纯文本" if image_mode == "text" else "OCR 结构化"
    if suffix == ".pdf":
        return "文本层优先"
    if suffix in {".docx", ".doc"}:
        return "DOCX 直读"
    if suffix in {".md", ".markdown", ".txt"}:
        return "Markdown 直读"
    return "表格直读"


def parse_stage(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in IMAGE_SUFFIXES or suffix in {".pdf", ".docx", ".doc"}:
        return "OCR 识别" if suffix in IMAGE_SUFFIXES else "读取内容"
    return "读取内容"


def parse_plan_label(provenance: dict) -> str:
    """The scheme that actually produced the pages, in the queue's words."""
    channel = provenance.get("parse_channel")
    direct = {
        "pdf-text": "文本层直读",
        "docx-direct": "DOCX 直读",
        "markdown": "Markdown 直读",
        "table": "表格直读",
    }
    if channel in direct:
        return direct[channel]
    if channel in {"ocr", "ocr-text"}:
        kind = "纯文本" if channel == "ocr-text" else "结构化"
        model = provenance.get("ocr_model")
        return f"OCR {kind} · {model}" if model else f"OCR {kind}"
    return "自动"
