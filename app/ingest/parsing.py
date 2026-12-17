"""Source decoding, PDF bookmark reconciliation and OCR fallback."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .outline import read_pdf_outline as read_pdf_bookmarks_impl
from ..config import Settings
from ..ocr.models import Bookmark, ParsedDocument
from ..ocr.providers import BaseOcrProvider, build_ocr_provider
from .docx_direct import parse_docx_direct
from .pdf_text import parse_pdf_text
from .word import convert_docx
from .formats import IMAGE_SUFFIXES, TABLE_SUFFIXES
from .text_sources import parse_markdown


logger = logging.getLogger(__name__)


BOOKMARKS_FILE = "bookmarks.json"


def save_bookmarks(settings: Settings, doc_id: str, bookmarks: list[Bookmark]) -> None:
    if not bookmarks:
        return
    path = settings.ocr_dir / doc_id / BOOKMARKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {
            "level": bookmark.level,
            "title": bookmark.title,
            "page_index": bookmark.page_index,
            "heading_num": bookmark.heading_num,
            "from_outline": bookmark.from_outline,
        }
        for bookmark in bookmarks
    ]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_bookmarks(settings: Settings, doc_id: str) -> list[Bookmark]:
    path = settings.ocr_dir / doc_id / BOOKMARKS_FILE
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    bookmarks: list[Bookmark] = []
    for item in payload:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        bookmarks.append(
            Bookmark(
                level=int(item.get("level") or 1),
                title=title,
                page_index=max(0, int(item.get("page_index") or 0)),
                heading_num=item.get("heading_num"),
                from_outline=bool(item.get("from_outline")),
            )
        )
    return bookmarks


def read_pdf_bookmarks(path: Path) -> list[Bookmark]:
    try:
        entries = read_pdf_bookmarks_impl(path)
    except Exception:
        return []
    return [
        Bookmark(
            level=int(entry.get("level") or 1),
            title=str(entry["title"]),
            page_index=max(0, int(entry.get("page") or 1) - 1),
            from_outline=True,
        )
        for entry in entries
        if entry.get("title")
    ]


_TERMINAL_SECTIONS = {
    "references",
    "bibliography",
    "acknowledgements",
    "acknowledgments",
}


def _canon_bookmark_title(title: str | None) -> str:
    from .heading import parse_heading

    parsed = parse_heading(title or "")
    text = parsed[1] if parsed else (title or "")
    return "".join(text.split()).lower()


def _prefer_outline_bookmarks(synth: list[Bookmark], path: Path) -> list[Bookmark]:
    """The authored PDF outline beats text-line heading heuristics.

    Heading heuristics over the text layer misread equation lines and page
    furniture as headings; the outline is metadata the authoring tool wrote.
    Trust it whenever it survives junk filtering as a real tree (enough
    entries, and either nested levels or a solid flat list). A PDF whose
    outline is junk or missing keeps the heuristic bookmarks — this is a
    per-document decision, not a format rule.

    The outline often omits what the body text carries: section numbers
    (arXiv outlines title entries "Introduction", the page prints
    "1 Introduction") and terminal sections such as References. Both are
    recovered from the heuristic bookmarks so the chunker can split a page
    at "2 Background" and the last chapter cannot swallow the bibliography.
    """
    outline = read_pdf_bookmarks(path)
    if len(outline) < 2:
        return synth
    from .bookmarks import filter_bookmarks

    kept = filter_bookmarks(outline)
    levels = {bookmark.level for bookmark in kept}
    if len(kept) >= 3 and (len(levels) >= 2 or len(kept) >= 5):
        return _enrich_outline(outline, synth)
    return synth


def _enrich_outline(
    outline: list[Bookmark], synth: list[Bookmark]
) -> list[Bookmark]:
    """Fill outline entries from the text layer: numbers and terminal sections."""
    numbers: dict[str, str] = {}
    terminal: list[Bookmark] = []
    for bookmark in synth:
        key = _canon_bookmark_title(bookmark.title)
        if not key:
            continue
        if bookmark.heading_num and key not in numbers:
            numbers[key] = bookmark.heading_num
        if (
            key in _TERMINAL_SECTIONS
            and bookmark.heading_num is None
            and all(key != _canon_bookmark_title(item.title) for item in terminal)
        ):
            terminal.append(bookmark)

    enriched: list[Bookmark] = []
    seen: set[str] = set()
    changed = False
    for bookmark in outline:
        key = _canon_bookmark_title(bookmark.title)
        seen.add(key)
        heading_num = bookmark.heading_num or numbers.get(key)
        if heading_num and heading_num != bookmark.heading_num:
            changed = True
            bookmark = Bookmark(
                level=bookmark.level,
                title=bookmark.title,
                page_index=bookmark.page_index,
                heading_num=heading_num,
                from_outline=bookmark.from_outline,
            )
        enriched.append(bookmark)

    for bookmark in terminal:
        key = _canon_bookmark_title(bookmark.title)
        if key in seen:
            continue
        changed = True
        enriched.append(
            Bookmark(
                level=1,
                title=bookmark.title,
                page_index=bookmark.page_index,
                heading_num=bookmark.heading_num,
                from_outline=False,
            )
        )
    if not changed:
        return outline
    # Page order is the reading order the outline already follows; a stable
    # sort keeps same-page entries in outline order.
    enriched.sort(key=lambda item: item.page_index)
    return enriched


def image_to_pdf(path: Path, target: Path) -> Path:
    """Wrap an image as a one-page PDF so every OCR provider can read it.

    Providers speak ``parse_pdf`` only; converting with Pillow (already a
    dependency) gives the image entry point the whole existing pipeline —
    OCR, blocks, resources, chunks — without a provider-specific branch.
    EXIF orientation is applied first so phone photos are not sideways.
    """
    from PIL import Image, ImageOps

    target.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(path) as opened:
        frames = []
        try:
            while True:
                frame = ImageOps.exif_transpose(opened.copy())
                if frame.mode not in ("RGB", "L"):
                    if frame.mode in ("RGBA", "LA", "P"):
                        background = Image.new("RGB", frame.size, (255, 255, 255))
                        rgba = frame.convert("RGBA")
                        background.paste(rgba, mask=rgba.split()[-1])
                        frame = background
                    else:
                        frame = frame.convert("RGB")
                frames.append(frame)
                opened.seek(opened.tell() + 1)
        except EOFError:
            pass
        if not frames:
            raise ValueError(f"image has no readable frames: {path}")
        frames[0].save(
            target,
            "PDF",
            save_all=len(frames) > 1,
            append_images=frames[1:],
            resolution=150.0,
        )
    return target


def _docx_direct_has_text(parsed: ParsedDocument) -> bool:
    """A page-image DOCX parses to pages but almost no text; send it to OCR."""
    chars = sum(
        len(block.content)
        for page in parsed.pages
        for block in page.blocks
        if block.content
    )
    return chars >= max(20, parsed.page_count * 20)


async def _parse(
    path: Path,
    doc_id: str,
    settings: Settings,
    ocr_client: BaseOcrProvider | None,
    ocr_settings: Settings | None = None,
    provenance: dict | None = None,
    image_mode: str = "structured",
    force_ocr: bool = False,
) -> ParsedDocument:
    """Parse one file into pages.

    ``ocr_settings`` is the resolved OCR configuration (DB default endpoint
    or .env fallback, see ``app.ocr.endpoints``); when omitted the caller's
    settings are used, which keeps every existing caller working.

    ``provenance`` (optional dict) records how the pages were obtained:
    ``parse_channel`` (pdf-text / docx-direct / ocr / ocr-text / markdown /
    xlsx), ``ocr_used`` and the provider's ``ocr_provider`` /
    ``ocr_model`` / ``ocr_job_id``.

    ``image_mode`` applies to standalone images only: ``structured`` (the
    default, current behaviour) or ``text`` (one plain-text document, see
    ``_prepare_plain_text``). It never changes how PDFs/DOCX are parsed.

    ``force_ocr`` skips the direct text layer and goes straight to OCR for
    PDF/DOCX. It is how a corpus that was ingested before OCR existed can be
    rebuilt on OCR pages even when the file's text layer is readable.
    """
    ocr_settings = ocr_settings or settings
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        if ocr_client is None and not force_ocr:
            try:
                parsed = parse_pdf_text(path)
            except Exception:
                logger.warning(
                    "PDF text-layer parse failed; falling back to OCR",
                    exc_info=True,
                )
                parsed = None
            if parsed is not None:
                parsed.bookmarks = _prefer_outline_bookmarks(parsed.bookmarks, path)
                from .pdf_media import attach_pdf_text_media

                attach_pdf_text_media(path, parsed, settings.ocr_dir / doc_id)
                _record_parse(provenance, parsed, "pdf-text")
                return parsed
            logger.info("PDF text layer unusable; falling back to OCR")
        client = ocr_client or build_ocr_provider(ocr_settings)
        parsed = await client.parse_pdf(path, settings.ocr_dir / doc_id)
        parsed.bookmarks = read_pdf_bookmarks(path)
        _record_parse(provenance, parsed, "ocr", ocr_settings)
        return parsed
    if suffix in {".docx", ".doc"}:
        if ocr_client is None and not force_ocr:
            try:
                parsed = parse_docx_direct(path)
                if parsed.pages and _docx_direct_has_text(parsed):
                    _record_parse(provenance, parsed, "docx-direct")
                    return parsed
                logger.info(
                    "DOCX direct parse found little text; falling back to Word->PDF->OCR"
                )
            except Exception:
                logger.warning(
                    "DOCX direct parse failed; falling back to Word->PDF->OCR",
                    exc_info=True,
                )

        conversion = convert_docx(
            path, settings.incite_data_dir / "converted" / f"{doc_id}.pdf"
        )
        client = ocr_client or build_ocr_provider(ocr_settings)
        parsed = await client.parse_pdf(conversion.pdf_path, settings.ocr_dir / doc_id)
        parsed.bookmarks = conversion.bookmarks or read_pdf_bookmarks(conversion.pdf_path)
        _record_parse(provenance, parsed, "ocr", ocr_settings)
        return parsed
    if suffix in {".md", ".markdown", ".txt"}:
        parsed = parse_markdown(path)
        _record_parse(provenance, parsed, "markdown")
        return parsed
    if suffix in TABLE_SUFFIXES:
        # shortcut: 表格类入库在 Web 与 CLI 均已禁用（2026-11-24 产品决策，
        # 等待无目录文档适配方案再放开）。解析函数保留供 reindex/export 使用。
        raise ValueError(
            f"{suffix} (spreadsheet) is not supported for ingest yet; "
            "convert to PDF/Word/Markdown and ingest that"
        )
    if suffix in IMAGE_SUFFIXES:
        # No text layer exists for a standalone image, so this always OCRs.
        pdf_path = image_to_pdf(
            path, settings.incite_data_dir / "converted" / f"{doc_id}.pdf"
        )
        client = ocr_client or build_ocr_provider(ocr_settings or settings)
        parsed = await client.parse_pdf(pdf_path, settings.ocr_dir / doc_id)
        format_ = "image-text" if image_mode == "text" else "image"
        parsed.metadata = {**(parsed.metadata or {}), "format": format_}
        _record_parse(
            provenance, parsed, "ocr-text" if image_mode == "text" else "ocr", ocr_settings
        )
        return parsed
    raise ValueError(f"unsupported file type: {suffix}")


def _record_parse(
    provenance: dict | None,
    parsed: ParsedDocument,
    channel: str,
    ocr_settings: Settings | None = None,
) -> None:
    """Copy how these pages were produced into ``provenance``."""
    if provenance is None:
        return
    meta = parsed.metadata or {}
    ocr_used = channel in {"ocr", "ocr-text"}
    provenance.update(
        {
            "parse_channel": channel,
            "ocr_used": ocr_used,
            "ocr_provider": (meta.get("ocr_provider") if ocr_used else None)
            or (ocr_settings.incite_ocr_provider if ocr_used and ocr_settings else None),
            "ocr_model": (meta.get("ocr_model") if ocr_used else None),
            "ocr_job_id": meta.get("job_id") if ocr_used else None,
            "bookmark_count": len(parsed.bookmarks or []),
            "garbled_pages": list(meta.get("garbled_pages") or []),
        }
    )
