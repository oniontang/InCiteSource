"""Consolidate lessons and retrieve them for future tasks."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import utcnow_iso
from .models import Task, Lesson


def _lesson_key(trigger: str, issue: str) -> str:
    """Normalized identity for consolidation.

    Two lessons are "the same" when their trigger and issue say the same
    thing after whitespace/punctuation folding. The solution may improve on
    re-observation, so it is not part of the key.
    """
    import re as _re

    def fold(value: str) -> str:
        return _re.sub(r"[\s,，。.;；:：!！?？、\-—_/\\|()（）\[\]【】]+", "", (value or "")).lower()

    return f"{fold(trigger)}|{fold(issue)}"


async def lesson_write(
    db: AsyncSession,
    trigger: str,
    issue: str,
    solution: str,
    author_agent: str,
    keywords: str | None = None,
    task_id: str | None = None,
    doc_id: str | None = None,
    author_session: str | None = None,
) -> Lesson:
    """Record a lesson, consolidating with an existing identical one.

    ADR-0002 §11.3: the same pitfall observed again bumps ``support_count``
    and refreshes the solution instead of inserting a duplicate row. The
    table then reflects "how often this bit us", which is what makes a
    lesson rank above a one-off remark.

    ``author_session`` is the server-assigned connection id. One connection
    may contribute to a given lesson only once: a repeat submission from the
    same session neither bumps ``support_count`` nor overwrites the solution
    text, so an agent cannot inflate a lesson's rank (or clobber another
    agent's fix) by resubmitting it (S4).
    """
    import json as _json

    if not trigger.strip() or not issue.strip() or not solution.strip():
        raise ValueError("trigger, issue and solution are required")
    if not author_agent:
        raise ValueError("author_agent is required")
    if task_id is not None and await db.get(Task, task_id) is None:
        raise ValueError(f"task not found: {task_id}")

    key = _lesson_key(trigger, issue)
    existing = None
    for candidate in (await db.execute(select(Lesson))).scalars().all():
        if _lesson_key(candidate.trigger, candidate.issue) == key:
            existing = candidate
            break
    if existing is not None:
        try:
            contributors = (
                _json.loads(existing.contributor_sessions)
                if existing.contributor_sessions
                else []
            )
        except (ValueError, TypeError):
            contributors = []
        if not isinstance(contributors, list):
            contributors = []
        if author_session and author_session in contributors:
            # Same connection again: no rank inflation, no solution overwrite.
            return existing
        existing.support_count = (existing.support_count or 1) + 1
        existing.solution = solution.strip()
        if keywords:
            existing.keywords = keywords
        if doc_id:
            existing.doc_id = doc_id
        if author_session:
            contributors.append(author_session)
            existing.contributor_sessions = _json.dumps(contributors)
        existing.updated_at = utcnow_iso()
        await db.flush()
        return existing

    lesson = Lesson(
        trigger=trigger.strip(),
        issue=issue.strip(),
        solution=solution.strip(),
        keywords=keywords,
        author_agent=author_agent,
        task_id=task_id,
        doc_id=doc_id,
        support_count=1,
        contributor_sessions=(
            _json.dumps([author_session]) if author_session else None
        ),
    )
    db.add(lesson)
    await db.flush()
    return lesson


def _lesson_terms(value: str) -> list[str]:
    """Tokenize a lesson query for matching, Chinese included.

    Splitting only on whitespace/punctuation made a natural Chinese
    sentence one long token, so a long phrase matched nothing while one of
    its component words matched. jieba (already the index tokenizer) plus a
    character-bigram fallback gives the sentence its component terms.
    """
    import re as _re

    import jieba

    raw = (value or "").strip()
    if not raw:
        return []
    terms: list[str] = []

    def add(term: str) -> None:
        term = term.strip().lower()
        if len(term) < 2:
            return
        if term not in terms:
            terms.append(term)

    # Whitespace/punctuation groups first: keeps identifiers and English
    # phrases ("rule_merge", "short-chunks") intact.
    for group in _re.split(r"[\s,，;；。.!！?？、/|:：()（）\[\]【】]+", raw):
        add(group)
    for term in jieba.lcut_for_search(raw):
        add(term)

    # jieba segments unknown compounds into single characters; recover the
    # overlapping bigrams so a term that only exists inside the sentence is
    # still searchable.
    compact = _re.sub(r"[\s,，;；。.!！?？、/|:：()（）\[\]【】]+", "", raw)
    if len(compact) >= 2 and not any(char.isascii() for char in compact):
        for index in range(len(compact) - 1):
            add(compact[index : index + 2])
    return terms


async def lesson_search(
    db: AsyncSession,
    query: str,
    top_k: int = 5,
) -> list[Lesson]:
    """Match lessons whose trigger/keywords/issue share words with the query.

    Small table, so scoring is in Python; relevance is the total length of
    the distinct matched terms (a matched 4-character term says more than a
    matched 2-character term), then ``support_count`` so a pitfall seen
    fifty times outranks a one-off remark on the same topic.
    """
    words = _lesson_terms(query)
    if not words:
        return []
    lessons = (await db.execute(select(Lesson))).scalars().all()

    def _score(lesson: Lesson) -> tuple:
        haystack = " ".join(
            filter(None, [lesson.trigger, lesson.keywords or "", lesson.issue])
        ).lower()
        matched = [word for word in words if word in haystack]
        relevance = sum(len(word) for word in matched)
        return (relevance, lesson.support_count or 1)

    scored = [(_score(lesson), lesson) for lesson in lessons]
    scored = [(score, lesson) for score, lesson in scored if score[0] > 0]
    scored.sort(key=lambda pair: (-pair[0][0], -pair[0][1], pair[1].id))
    return [lesson for _, lesson in scored[: max(1, min(top_k, 20))]]


def lesson_out(lesson: Lesson) -> dict:
    return {
        "id": lesson.id,
        "trigger": lesson.trigger,
        "issue": lesson.issue,
        "solution": lesson.solution,
        "keywords": lesson.keywords,
        "author_agent": lesson.author_agent,
        "task_id": lesson.task_id,
        "doc_id": lesson.doc_id,
        "support_count": lesson.support_count,
        "created_at": lesson.created_at,
        "updated_at": lesson.updated_at,
    }
