"""Compatibility imports for callers of the original FTS module."""

from __future__ import annotations

from .terms import (
    STOP_WORDS,
    term_synonyms,
    _expand_synonyms,
    IDENT_RE,
    seg_index,
    count_tokens,
    seg_query,
    build_match,
    build_doc_match,
)
from .writer import index_doc_row, segment_chunks, index_document
from .filters import FILTER_KEYS, doc_ids_for_filters
from .lexical import dedupe_highlight, search_doc_ids, search_chunks
from .search import scoped_miss_status, scoped_miss_hint, scoped_search
