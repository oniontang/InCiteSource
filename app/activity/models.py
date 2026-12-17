"""ORM mappings shared across activity operations."""

from __future__ import annotations

from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base, utcnow_iso


class Erratum(Base):
    """A flagged error in InCiteSource content, with its own lifecycle.

    Kept separate from the append-only Activity log: the log records that
    someone flagged/verified something; the erratum row is the live state
    retrieval consults. Original content is never edited — corrections
    ride alongside it.

    scope selects the dialect of "this content is not usable as-is":
    - "error": a mistake in the text (OCR damage, mistranslation, typo);
    - "superseded": a legal document/clause was replaced by another
      (article repealed, standard revised) — supersedes_* names the
      replacement;
    - "retracted": an academic work was withdrawn (publisher retraction)
      and must not be cited without the retraction notice.
    """

    __tablename__ = "errata"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    node_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    chunk_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default="error", index=True)
    supersedes_doc_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    supersedes_node_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="proposed", index=True)
    proposed_by: Mapped[str] = mapped_column(String(80), nullable=False)
    confirmed_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    activity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(
        String(40), nullable=False, default=utcnow_iso, onupdate=utcnow_iso
    )


class UsageLog(Base):
    """Auto-logged retrieval usage: which query surfaced which chunk, and
    whether an agent actually used it (mark_used). Feeds future relevance
    weighting: chunks repeatedly marked used are probably the good ones.
    """

    __tablename__ = "usage_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    query: Mapped[str] = mapped_column(String(1000), nullable=False)
    tool: Mapped[str] = mapped_column(String(20), nullable=False, default="search")
    doc_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    node_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    chunk_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    rank: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    used: Mapped[bool] = mapped_column(Integer, nullable=False, default=0, index=True)
    actor_agent: Mapped[str | None] = mapped_column(String(80), nullable=True)
    task_id: Mapped[str | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utcnow_iso)


class Task(Base):
    """A first-class task that spans sessions and agents.

    One task is one unit of work agents cooperate on: they attach reads,
    cites, notes and handoffs to it so the next agent can see exactly
    what material was used and what came of it.
    """

    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    goal: Mapped[str | None] = mapped_column(Text, nullable=True)
    # task | gangmu-review — a work type, so a review order can be listed
    # apart from ordinary agent tasks (self-evolution §5.2).
    kind: Mapped[str] = mapped_column(
        String(30), nullable=False, default="task", server_default="task"
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    owner_agent: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(
        String(40), nullable=False, default=utcnow_iso, onupdate=utcnow_iso
    )


class Activity(Base):
    """Append-only activity log: read / cite / note / handoff / erratum / review.

    Never superseded and never edited — a correction is a new row (kind
    "review") that replies to the erratum's id. Filterable by task, doc,
    node, agent, kind and time.
    """

    __tablename__ = "activities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    task_id: Mapped[str | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    doc_id: Mapped[str | None] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=True, index=True
    )
    node_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    chunk_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_agent: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    session_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply_to: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utcnow_iso, index=True)


class Lesson(Base):
    """Structured lessons learned: when it applies, what went wrong, what
    to do. Retrieved by trigger keywords when a new task starts — so the
    same pitfall is not stepped in twice by a different agent.

    ``support_count`` is the consolidation signal (borrowed from
    altk-evolve): re-observing the same lesson bumps the count instead of
    inserting a duplicate, so a lesson seen fifty times ranks above one seen
    once, and the table does not grow a copy per run.
    """

    __tablename__ = "lessons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trigger: Mapped[str] = mapped_column(String(500), nullable=False)
    issue: Mapped[str] = mapped_column(Text, nullable=False)
    solution: Mapped[str] = mapped_column(Text, nullable=False)
    keywords: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    author_agent: Mapped[str] = mapped_column(String(80), nullable=False)
    task_id: Mapped[str | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    doc_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    support_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # JSON array of session ids that contributed to this lesson. Used so one
    # connection cannot inflate support_count by resubmitting the same lesson
    # (S4). Nullable: rows written before this column have no history.
    contributor_sessions: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utcnow_iso)
    updated_at: Mapped[str] = mapped_column(
        String(40), nullable=False, default=utcnow_iso, onupdate=utcnow_iso
    )


class Score(Base):
    """Outcome evaluation for a task, kept separate from the activity log.
    dimension e.g. hit_rate / correctness / rework; value numeric or
    textual; by records who scored. Feed-back target for usage weighting.
    """

    __tablename__ = "scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dimension: Mapped[str] = mapped_column(String(40), nullable=False)
    value: Mapped[str] = mapped_column(String(200), nullable=False)
    by: Mapped[str] = mapped_column(String(80), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False, default=utcnow_iso)
