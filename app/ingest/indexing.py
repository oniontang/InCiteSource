"""Prepare detached index rows before publishing them in a short transaction."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..index.terms import count_tokens
from ..index.writer import index_document, segment_chunks
from ..index.resources import link_resources
from ..models import Chunk, Document, Resource, TocNode
from ..ocr.models import ParsedDocument
from ..ocr.parser import page_text
from .chunker import chunk_document, chunk_ranges_by_node
from .summarize import extractive_summary, extract_keywords
from .toc import TocNodeData, anchor_nodes, build_toc
from .media import prepare_resources


@dataclass
class PreparedIndex:
    toc: list[TocNodeData]
    nodes: list[TocNode]
    chunks: list[Chunk]
    keywords: str | None
    resources: list[Resource]
    segmented: list[tuple[str, str]] = field(init=False)

    def __post_init__(self) -> None:
        self.segmented = segment_chunks(self.chunks)


async def prepare_index(
    doc_id: str, parsed: ParsedDocument, settings: Settings, *,
    plain_text: bool, toc_trace: dict, ocr_settings: Settings,
    resource_settings: Settings,
) -> PreparedIndex:
    """No session here: model calls and downloads must never hold a writer."""
    if plain_text:
        return _prepare_plain_text(doc_id, parsed, settings)
    started = time.monotonic()
    toc = await asyncio.to_thread(build_toc, doc_id, parsed, settings, trace=toc_trace)
    if toc_trace.get("llm_used"):
        toc_trace["llm_elapsed_ms"] = int((time.monotonic() - started) * 1000)
    chunk_data = chunk_document(
        parsed,
        toc,
        max_chars=settings.incite_max_chunk_chars,
        overlap=settings.incite_chunk_overlap,
    )

    chunk_models = [
        Chunk(
            doc_id=doc_id,
            node_id=chunk.node_id,
            chunk_index=chunk.chunk_index,
            content=chunk.content,
            heading_path=chunk.heading_path,
            page_start=chunk.page_start,
            page_end=chunk.page_end,
            token_count=count_tokens(chunk.content),
        )
        for chunk in chunk_data
    ]

    chunk_ranges = chunk_ranges_by_node(toc, chunk_data)

    # Document summaries are deliberately left empty (ADR-0002 §7.2 revised):
    # an extractive "first 300 chars" summary just repeats the document's
    # boilerplate preamble, and a TOC-derived one only restates what
    # ``get_toc`` already returns. Both were measured as noise. The field
    # stays for a future LLM-written or hand-written summary, which matters
    # for documents whose filename does not describe their content.
    # Keywords are still generated: they are a real document-filter signal
    # in ``search_doc_ids``.
    summary_text = " ".join(
        chunk.content for chunk in chunk_data[:3]
    ).strip()
    keywords = extract_keywords(summary_text, 8) if summary_text else None

    chunk_by_index = {chunk.chunk_index: chunk for chunk in chunk_data}
    first_chunk_by_node: dict[str, str] = {}
    for chunk in chunk_data:
        if chunk.node_id and chunk.node_id not in first_chunk_by_node:
            first_chunk_by_node[chunk.node_id] = chunk.content

    def _node_summary(node_id: str) -> str | None:
        content = first_chunk_by_node.get(node_id)
        if content:
            return extractive_summary(content, 200)
        start, end = chunk_ranges.get(node_id, (None, None))
        if start is None or end is None:
            return None
        for index in range(start, end + 1):
            chunk = chunk_by_index.get(index)
            if chunk is not None:
                return extractive_summary(chunk.content, 200)
        return None

    nodes = []
    for node in toc:
        chunk_start, chunk_end = chunk_ranges.get(node.node_id, (None, None))
        nodes.append(
            TocNode(
                doc_id=doc_id,
                node_id=node.node_id,
                parent_id=node.parent_id,
                level=node.level,
                heading_num=node.heading_num,
                title=node.title,
                heading_path=node.heading_path,
                page_start=node.page_start,
                page_end=node.page_end,
                chunk_start=chunk_start,
                chunk_end=chunk_end,
                summary=_node_summary(node.node_id),
                source=node.source,
                confidence=node.confidence,
            )
        )

    resources = await prepare_resources(doc_id, parsed, resource_settings, ocr_settings)
    return PreparedIndex(toc, nodes, chunk_models, keywords, resources)


async def persist_index(db: AsyncSession, doc: Document, index: PreparedIndex) -> None:
    """Publish all derived rows together. The caller owns the transaction."""
    if not doc.keywords:
        doc.keywords = index.keywords
    db.add_all(index.nodes)
    db.add_all(index.chunks)
    await db.flush()
    await index_document(db, doc, index.chunks, segmented=index.segmented)
    if index.resources:
        db.add_all(index.resources)
        await db.flush()
        await link_resources(db, doc.id)


def _split_plain_text(text_value: str, max_chars: int, overlap: int) -> list[str]:
    """Size-based split for the image text mode (no headings to split on)."""
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text_value or "")
    value = re.sub(r"\n{3,}", "\n\n", value).strip()
    if not value:
        return []
    max_chars = max(1, max_chars)
    overlap = max(0, min(overlap, max_chars - 1))
    pieces: list[str] = []
    start = 0
    while start < len(value):
        end = min(start + max_chars, len(value))
        if end < len(value):
            cut = value.rfind("\n", start + max_chars // 2, end)
            if cut > start:
                end = cut
        piece = value[start:end].strip()
        if piece:
            pieces.append(piece)
        if end >= len(value):
            break
        start = max(end - overlap, start + 1)
    return pieces


def _prepare_plain_text(
    doc_id: str,
    parsed: ParsedDocument,
    settings: Settings,
) -> PreparedIndex:
    """Prepare an image as one flat, searchable text document.

    The 纯文本 upload mode keeps the original image (``doc.file_path``) and
    its OCR text, but builds no TOC tree, no figure/table resources and no
    heading-derived chunks: screenshots and chat logs rarely have a real
    structure, and a fake TOC made them harder to read.
    """
    body = "\n\n".join(
        part for part in (page_text(page) for page in parsed.pages) if part.strip()
    ).strip()
    last_page = max(parsed.page_count - 1, 0)
    node = TocNodeData(
        node_id=f"{doc_id}:root",
        parent_id=None,
        level=1,
        heading_num=None,
        title="全文",
        heading_path="全文",
        page_start=0,
        page_end=last_page,
        source="plain",
        confidence=0.3,
    )
    anchor_nodes(doc_id, [node])

    pieces = _split_plain_text(
        body, settings.incite_max_chunk_chars, settings.incite_chunk_overlap
    )
    chunks = [
        Chunk(
            doc_id=doc_id,
            node_id=node.node_id,
            chunk_index=index,
            content=piece,
            heading_path="全文",
            page_start=0,
            page_end=last_page,
            token_count=count_tokens(piece),
        )
        for index, piece in enumerate(pieces)
    ]
    keywords = extract_keywords(body[:4000], 8) if body else None
    row = TocNode(
        doc_id=doc_id,
        node_id=node.node_id,
        parent_id=None,
        level=1,
        heading_num=None,
        title=node.title,
        heading_path=node.heading_path,
        page_start=0,
        page_end=last_page,
        chunk_start=0 if chunks else None,
        chunk_end=len(chunks) - 1 if chunks else None,
        summary=extractive_summary(chunks[0].content, 200) if chunks else None,
        source=node.source,
        confidence=node.confidence,
    )
    return PreparedIndex([node], [row], chunks, keywords, [])
