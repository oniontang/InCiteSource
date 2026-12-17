"""Resolve structured search filters to document IDs."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Document


FILTER_KEYS = {"doc_type", "source", "date_from", "date_to", "doc_ids", "doc_id"}


def _filter_string(filters: dict, key: str) -> str:
    value = filters[key]
    if not isinstance(value, str):
        raise ValueError(f"filter {key} 必须是字符串")
    return value


async def doc_ids_for_filters(
    db: AsyncSession, filters: dict
) -> list[str] | None:
    """Resolve document-metadata filters to a document-id list.

    ``None`` means "no filter"; ``[]`` means the filter matched no document,
    so the caller must return zero hits and never fall back to the whole
    library. Filters combine with AND: a document must satisfy every key.

    ``doc_id`` / ``doc_ids`` are the same selector — one singular, one
    plural — so the union of the ids they name is the allowed set.
    ``date_from`` / ``date_to`` compare ``Document.doc_date`` lexically
    (stored as ISO strings); a document with no date matches no date bound,
    because an unknown date is not "inside" any requested range.
    """
    if filters is None:
        return None
    if not isinstance(filters, dict):
        raise ValueError("filters 必须是对象（dict）")
    if not filters:
        return None
    unknown = set(filters) - FILTER_KEYS
    if unknown:
        raise ValueError(
            "未知 filter 键: "
            + "、".join(sorted(unknown))
            + "；可用: "
            + "、".join(sorted(FILTER_KEYS))
        )

    allowed: set[str] | None = None

    def _narrow(ids: list[str]) -> None:
        nonlocal allowed
        ids_set = set(ids)
        allowed = ids_set if allowed is None else allowed & ids_set

    for key in ("doc_type", "source"):
        if key in filters:
            value = _filter_string(filters, key)
            rows = await db.execute(
                select(Document.id).where(getattr(Document, key) == value)
            )
            _narrow(list(rows.scalars().all()))

    wanted: list[str] = []
    if "doc_id" in filters:
        wanted.append(_filter_string(filters, "doc_id"))
    if "doc_ids" in filters:
        value = filters["doc_ids"]
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            raise ValueError("filter doc_ids 必须是字符串列表")
        wanted.extend(value)
    if wanted:
        rows = await db.execute(
            select(Document.id).where(
                Document.id.in_(list(dict.fromkeys(wanted)))
            )
        )
        _narrow(list(rows.scalars().all()))

    for key, op in (("date_from", ">="), ("date_to", "<=")):
        if key in filters:
            value = _filter_string(filters, key).strip()
            # An empty/blank bound is not a bound: treat it as absent rather
            # than as an always-true comparison.
            if not value:
                continue
            column = Document.doc_date
            condition = column >= value if op == ">=" else column <= value
            rows = await db.execute(
                select(Document.id).where(column.is_not(None), condition)
            )
            _narrow(list(rows.scalars().all()))

    return None if allowed is None else sorted(allowed)
