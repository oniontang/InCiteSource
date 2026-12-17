"""Markdown and plain text parsing, plus table readers for legacy archives."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

import openpyxl

from ..ocr.models import Bookmark, OcrBlock, OcrPage, ParsedDocument


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")


def parse_markdown(path: Path) -> ParsedDocument:
    """Markdown/TXT: each heading starts a synthetic page; bookmarks carry levels."""
    # ``utf-8-sig`` strips a BOM: a leading U+FEFF otherwise hides the first
    # heading ("<BOM># 1 Scope") from ``_HEADING_RE`` and silently drops it.
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    lines = text.splitlines()

    sections: list[tuple[int, str, list[str]]] = []
    current: tuple[int, str, list[str]] | None = None
    for line in lines:
        match = _HEADING_RE.match(line.strip())
        if match:
            if current is not None:
                sections.append(current)
            current = (len(match.group(1)), match.group(2).strip(), [])
        elif current is not None:
            current[2].append(line)

    if current is not None:
        sections.append(current)

    if not sections:
        page = OcrPage(
            0,
            0,
            0,
            "",
            [OcrBlock("text", text.strip(), (0, 0, 100, 10), 0)],
            {},
            {},
        )
        return ParsedDocument(pages=[page], bookmarks=[], metadata={"format": "text"})

    pages: list[OcrPage] = []
    bookmarks: list[Bookmark] = []
    for index, (level, title, body) in enumerate(sections):
        blocks = [OcrBlock("paragraph_title", title, (0, 0, 100, 10), 0)]
        body_text = "\n".join(body).strip()
        if body_text:
            blocks.append(OcrBlock("text", body_text, (0, 20, 100, 30), 1))
        pages.append(OcrPage(index, 0, 0, "", blocks, {}, {}))
        bookmarks.append(Bookmark(level=level, title=title, page_index=index))
    return ParsedDocument(pages=pages, bookmarks=bookmarks, metadata={"format": "markdown"})


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).replace("\t", " ").replace("\n", " ").strip()


def _table_header(rows: list[list[str]]) -> tuple[list[str], list[list[str]], int]:
    """Split the first row off as a header when it looks like one.

    A header is a row of plain labels: no cell carries a digit. Anything
    else (``85℃``, ``-40``, ``第3批``) is data, so the row is kept as data
    and the columns get positional names. This matters for headerless
    exports: treating their first data row as a header would silently drop
    it from the index.
    """
    rows = [row for row in rows if any(cell for cell in row)]
    if not rows:
        return [], [], 0
    first = rows[0]
    has_digits = any(
        cell and any(char.isdigit() for char in cell) for cell in first
    )
    width = max(len(row) for row in rows)
    if not has_digits:
        header = [first[i] if i < len(first) and first[i] else f"列{i + 1}"
                  for i in range(width)]
        return header, rows[1:], 2
    return [f"列{i + 1}" for i in range(width)], rows, 1


def _render_row(header: list[str], row: list[str], row_number: int) -> str:
    """One row as ``列名: 值 | 列名: 值``.

    A cell's column name is repeated in every row on purpose: without it a
    bare value has no topic word around it, and BM25 can only match the
    number. ``第N行`` keeps the row identifiable when citing the slice.
    """
    cells = [
        f"{header[i] if i < len(header) else f'列{i + 1}'}: {value}"
        for i, value in enumerate(row)
        if value
    ]
    if not cells:
        return ""
    return f"第{row_number}行 | " + " | ".join(cells)


def _table_document(
    sheets: list[tuple[str, list[list[str]]]], fmt: str
) -> ParsedDocument:
    """A workbook / CSV as one page per sheet, one TOC node per sheet.

    The old xlsx parser put a whole sheet into a single text block, so the
    chunker produced one huge node and one slice — a structured table was
    effectively unsearchable. Here rows are rendered with their column names
    and packed into ``_TABLE_ROWS_PER_BLOCK``-row blocks, which the normal
    chunker splits at ``max_chars``; each sheet becomes a bookmark and
    therefore a TOC node.
    """
    pages: list[OcrPage] = []
    bookmarks: list[Bookmark] = []
    for index, (name, rows) in enumerate(sheets):
        title = (name or f"表{index + 1}").strip()[:200] or f"表{index + 1}"
        header, body, first_row_number = _table_header(rows)
        blocks = [OcrBlock("paragraph_title", title, (0, 0, 100, 10), 0)]
        for start in range(0, len(body), _TABLE_ROWS_PER_BLOCK):
            lines = []
            for offset, row in enumerate(body[start : start + _TABLE_ROWS_PER_BLOCK]):
                line = _render_row(header, row, first_row_number + start + offset)
                if line:
                    lines.append(line)
            if lines:
                blocks.append(
                    OcrBlock(
                        "text",
                        "\n".join(lines),
                        (0, 20, 100, 30),
                        len(blocks),
                    )
                )
        pages.append(OcrPage(index, 0, 0, "", blocks, {}, {}))
        bookmarks.append(Bookmark(level=1, title=title, page_index=index))
    return ParsedDocument(pages=pages, bookmarks=bookmarks, metadata={"format": fmt})


_TABLE_ROWS_PER_BLOCK = 40


def parse_xlsx(path: Path) -> ParsedDocument:
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    sheets: list[tuple[str, list[list[str]]]] = []
    try:
        for sheet in workbook.worksheets:
            rows = [
                [_cell_text(value) for value in row]
                for row in sheet.iter_rows(values_only=True)
            ]
            sheets.append((sheet.title, rows))
    finally:
        workbook.close()
    return _table_document(sheets, "xlsx")


def _read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_csv(path: Path) -> ParsedDocument:
    """CSV/TSV as a one-sheet table with header-aware, searchable rows.

    Delimiter and encoding are sniffed: bill exports are commonly UTF-8 BOM
    or GB18030, and `.tsv`/semicolon dumps are just CSV with another
    separator. A bad guess still yields rows, never an exception.
    """
    text = _read_text_file(path)
    sample = text[:64_000]
    delimiter = "\t" if path.suffix.lower() == ".tsv" else None
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;，")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = delimiter or ","
    rows = [
        [_cell_text(value) for value in row]
        for row in csv.reader(io.StringIO(text), delimiter=delimiter)
    ]
    return _table_document([(path.stem, rows)], "csv")
