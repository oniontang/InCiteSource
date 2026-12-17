"""Tokenization, configured synonyms and FTS match expressions."""

from __future__ import annotations

import re

import jieba

from ..config import get_settings
from ..identifiers import DOCUMENT_ID_RE
from ..textnorm import normalize_encoding_artifacts
from .seg import is_cjk as _is_cjk


STOP_WORDS = {
    "的", "了", "和", "是", "在", "我", "有", "就", "不", "人", "都", "一",
    "一个", "什么", "怎么", "如何", "这个", "那个", "可以", "需要", "进行",
    "the", "a", "an", "of", "to", "and", "or", "is", "are", "for", "in",
    "on", "with", "as", "by", "at", "be", "this", "that",
}

def term_synonyms(term: str) -> tuple[str, ...]:
    """Alternatives for a query term, from the optional configured map.

    The map is generic and empty by default: a library that wants
    cross-language or domain aliases supplies its own dictionary through
    ``INCITE_SEARCH_SYNONYMS``, a JSON object mapping a term to a list
    of alternatives.
    """
    synonyms = get_settings().incite_search_synonyms or {}
    return tuple(synonyms.get((term or "").lower(), ()))


def _expand_synonyms(terms: list[str]) -> list[str]:
    """Add configured synonyms for each term; original terms come first."""
    expanded: list[str] = []
    for term in terms:
        if term not in expanded:
            expanded.append(term)
        for synonym in term_synonyms(term):
            if synonym not in expanded:
                expanded.append(synonym)
    return expanded


# Tokens so common in document prose that matching them alone says nothing
# about relevance. When a query's only strong matches are generic tokens,
# BM25 ranks whichever chunk repeats them most; the refinement pass below
# re-runs the distinctive terms. This list is deliberately document-generic.
_GENERIC_TOKENS = {
    "要求", "说明", "方法", "条件", "范围", "规定",
    "文件", "资料", "概述", "简介", "程序", "过程",
    "内容", "部分", "方面", "情况", "一般", "相关",
    "主要", "基本", "目的", "适用", "包括", "以及",
}

IDENT_RE = re.compile(
    rf"(?:{DOCUMENT_ID_RE.pattern})"
    r"|\d+(?:\.\d+){1,4}"
    r"|\d+(?:\.\d+)?\s*(?:℃|°C|%|mm|cm|m|s|min|h|Hz|kHz|MPa|kPa|V|A|W)",
    re.IGNORECASE,
)


def seg_index(value: str) -> str:
    """Index-time segmentation: jieba search-mode subwords.

    ``jieba.lcut_for_search`` emits a word and its useful subwords, which
    FTS5 stores as separate tokens. CJK character n-grams are out of the
    active matching path (they make meaningless queries match random prose);
    the ``app.index.seg`` module supplies them as an explicit capability the
    Context Hub engine inherits, but the lexical layer here stays word-based.
    """
    return " ".join(jieba.lcut_for_search(value or ""))


def count_tokens(value: str) -> int:
    """Token count using the same segmentation as indexing."""
    return len(jieba.lcut(value or ""))


def seg_query(value: str) -> list[str]:
    words = jieba.lcut(value or "")
    kept: list[str] = []
    for word in words:
        token = word.strip()
        if not token or token in STOP_WORDS or token.isspace():
            continue
        # Keep multi-character tokens as before. Also keep single-character
        # CJK ideographs: in Chinese a lone character is a real query
        # ("泵", "阀", "水") and dropping it made such searches return
        # nothing (B7). Single ASCII/digit tokens stay filtered as noise.
        if len(token) >= 2 or _is_cjk(token):
            kept.append(token)
    return kept


def _quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def build_match(query: str) -> str:
    return _build_match(query, drop_identifiers=False)


def build_doc_match(query: str) -> str:
    """AND-of-groups match for document-level filtering.

    Chunk search ORs the terms and lets BM25 rank; a document *filter*
    must narrow instead, so every query term (with its synonyms as
    alternatives) has to appear.

    Identifiers are stripped: an identifier is indexed with its spaces
    removed, so it can never match as a phrase. Callers match identifiers
    against the compacted title instead.
    """
    query = normalize_encoding_artifacts((query or "").strip())
    if not query:
        return ""
    spans = [match.span() for match in IDENT_RE.finditer(query)]
    for start, end in sorted(spans, reverse=True):
        query = query[:start] + " " + query[end:]

    groups: list[list[str]] = []
    for term in seg_query(query):
        group = [term]
        for synonym in term_synonyms(term):
            if synonym not in group:
                group.append(synonym)
        groups.append(group)
    if not groups:
        return ""
    return " AND ".join(
        "(" + " OR ".join(_quote(term) for term in dict.fromkeys(group)) + ")"
        for group in groups
    )


def _build_match(query: str, drop_identifiers: bool = False) -> str:
    query = (query or "").strip()
    if not query:
        return ""
    terms: list[str] = []
    if drop_identifiers:
        # The identifier channel already routed the query to documents; keep
        # the identifier out of body ranking or foreword/reference chunks
        # that repeat the standard number outrank the real content.
        spans = [m.span() for m in IDENT_RE.finditer(query)]
        for start, end in sorted(spans, reverse=True):
            query = query[:start] + " " + query[end:]
        query = query.strip()
        if not query:
            return ""
    else:
        for ident in IDENT_RE.findall(query):
            terms.append(_quote(ident))
    words = _expand_synonyms(seg_query(query))
    for word in words:
        # A synonym is often a multi-word phrase ("锂离子电池组"). The index
        # is built with ``seg_index`` (lcut_for_search), which splits such a
        # phrase into adjacent subwords, so quoting the whole phrase as a
        # single FTS phrase never matches (B4). Segment the expansion the
        # same way the index is segmented and OR the resulting tokens, so a
        # synonym contributes its real tokens instead of an unmatchable
        # phrase. Single-token terms are unaffected (one token in, one out).
        #
        # Character n-grams are deliberately NOT added here: they make a
        # meaningless query ("完全不存在的术语xyz") hit random prose through
        # common unigrams, which the no-hit contract (empty result + hint)
        # must preserve. The ``app.index.seg`` n-gram tokenizer ships as an
        # explicit capability for the Context Hub engine, out of this path.
        part_tokens = [tok for tok in seg_index(word).split() if tok]
        for token in part_tokens or [word]:
            terms.append(_quote(token))
    return " OR ".join(dict.fromkeys(terms))
