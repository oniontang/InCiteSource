"""Baseline for unversioned SQLite databases and additive schema repair."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ..models import Base


FTS_DDL = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
        title, heading, body,
        doc_id UNINDEXED, node_id UNINDEXED, chunk_id UNINDEXED,
        tokenize = 'unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
        title, summary, keywords,
        doc_id UNINDEXED,
        tokenize = 'unicode61 remove_diacritics 2'
    )
    """,
)


async def ensure_baseline(conn: AsyncConnection) -> None:
    await conn.run_sync(Base.metadata.create_all)
    for ddl in FTS_DDL:
        await conn.execute(text(ddl))
    await _patch_document_collection(conn)
    await _add_column_if_missing(conn, "collections", "name_key", "VARCHAR(80)")
    await _patch_legacy_columns(conn)


async def _patch_legacy_columns(conn: AsyncConnection) -> None:
    # tasks: work type (gangmu-review orders vs ordinary tasks)
    await _add_column_if_missing(
        conn, "tasks", "kind", "VARCHAR(30) NOT NULL DEFAULT 'task'"
    )

    # agent_notes: replies, issue links, sessions, task timeline
    rows = await conn.execute(text("PRAGMA table_info(agent_notes)"))
    names = {row[1] for row in rows.fetchall()}
    if names:
        await _add_column_if_missing(conn, "agent_notes", "reply_to", "INTEGER")
        await _add_column_if_missing(conn, "agent_notes", "issue_id", "VARCHAR(120)")
        await _add_column_if_missing(conn, "agent_notes", "session_id", "VARCHAR(64)")
        await _add_column_if_missing(conn, "agent_notes", "task_id", "VARCHAR(36)")
        # Append-only revision chain (see AgentNote / NoteRevision).
        await _add_column_if_missing(
            conn, "agent_notes", "current_rev", "INTEGER NOT NULL DEFAULT 1"
        )
        await _add_column_if_missing(conn, "agent_notes", "revised_at", "VARCHAR(40)")
        await _add_column_if_missing(conn, "agent_notes", "revised_by", "VARCHAR(80)")
        await _add_column_if_missing(conn, "agent_notes", "retracted_at", "VARCHAR(40)")
        await _add_column_if_missing(conn, "agent_notes", "retracted_reason", "TEXT")

    # ingest_runs: structural quality evidence. bookmark_count is what the
    # parser offered the TOC builder; garbled_pages is the JSON list of pages
    # whose text layer decoded to mojibake and was therefore not indexed.
    for column, ddl in (
        ("bookmark_count", "INTEGER"),
        ("garbled_pages", "TEXT"),
    ):
        await _add_column_if_missing(conn, "ingest_runs", column, ddl)

    # documents: live ingest progress (stage / percent / parse scheme) shown
    # by the 解析队列 page. Written before parsing starts so the queue can
    # list a document while OCR is still running. ``simhash`` is the 64-bit
    # near-duplicate fingerprint (see app/index/similarity.py); NULL until
    # computed, so older rows fall back to on-demand computation.
    for column, ddl in (
        ("stage", "VARCHAR(40)"),
        ("progress", "INTEGER"),
        ("parse_plan", "VARCHAR(80)"),
        ("simhash", "VARCHAR(16)"),
    ):
        await _add_column_if_missing(conn, "documents", column, ddl)

    # errata scope/supersedes columns (legal supersede + retraction)
    rows = await conn.execute(text("PRAGMA table_info(errata)"))
    names = {row[1] for row in rows.fetchall()}
    if names:
        await _add_column_if_missing(
            conn, "errata", "scope", "VARCHAR(20) NOT NULL DEFAULT 'error'"
        )
        await _add_column_if_missing(conn, "errata", "supersedes_doc_id", "VARCHAR(36)")
        await _add_column_if_missing(conn, "errata", "supersedes_node_id", "VARCHAR(120)")

    # per-endpoint reasoning effort (optional; NULL omits the field)
    await _add_column_if_missing(
        conn, "model_endpoints", "reasoning_effort", "VARCHAR(20)"
    )

    # bench scenario OCR dimension + per-run OCR columns
    await _add_column_if_missing(conn, "toc_bench_scenarios", "ocr_endpoint_ids", "TEXT")
    for column, ddl in (
        ("ocr_endpoint_id", "VARCHAR(36)"),
        ("ocr_label", "VARCHAR(120)"),
        ("ocr_status", "VARCHAR(10)"),
        ("ocr_elapsed_ms", "INTEGER"),
        ("ocr_error", "TEXT"),
    ):
        await _add_column_if_missing(conn, "toc_bench_runs", column, ddl)

    # ADR-0002 §8.2: the curator scores every document by usage heat each
    # run, which filters on (doc_id, node_id, used). Three single-column
    # indexes cannot answer that in one seek; this composite can.
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_usage_log_doc_node_used "
            "ON usage_log (doc_id, node_id, used)"
        )
    )

    # agent_runs: runs started outside the console. Old rows predate the
    # column set and belong to the built-in loop, hence the "console" default.
    await _add_column_if_missing(
        conn, "agent_runs", "source", "VARCHAR(20) NOT NULL DEFAULT 'console'"
    )
    await _add_column_if_missing(conn, "agent_runs", "session_id", "VARCHAR(80)")
    await _add_column_if_missing(conn, "agent_runs", "client", "VARCHAR(120)")
    await _add_column_if_missing(conn, "agent_runs", "last_seen_at", "VARCHAR(40)")
    # External runs belong to an activity-layer task (see app/agent/external.py).
    await _add_column_if_missing(conn, "agent_runs", "task_id", "VARCHAR(36)")
    # Per-run token ceiling; 0 = the built-in default in app.agent.runner.
    await _add_column_if_missing(conn, "agent_runs", "max_tokens", "INTEGER NOT NULL DEFAULT 0")
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_agent_runs_source "
            "ON agent_runs (source)"
        )
    )
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_agent_runs_session_id "
            "ON agent_runs (session_id)"
        )
    )

    # lessons.support_count / updated_at: consolidation state for
    # lesson dedup (ADR-0002 §11.3).
    await _add_column_if_missing(
        conn, "lessons", "support_count", "INTEGER NOT NULL DEFAULT 1"
    )
    if await _add_column_if_missing(conn, "lessons", "updated_at", "VARCHAR(40)"):
        await conn.execute(
            text("UPDATE lessons SET updated_at = created_at WHERE updated_at IS NULL")
        )
    # lessons.contributor_sessions: JSON array of the server-assigned sessions
    # that have contributed to this lesson, so one connection cannot inflate
    # support_count by re-submitting the same lesson (S4).
    await _add_column_if_missing(conn, "lessons", "contributor_sessions", "TEXT")

    # curation_outcomes: closed-loop verification state (self-evolution L2).
    # verify_json holds the before/after verifier metrics of one write;
    # survival tracks the observation window (pending → survived/regressed).
    await _add_column_if_missing(conn, "curation_outcomes", "verify_json", "TEXT")
    await _add_column_if_missing(
        conn, "curation_outcomes", "survival", "VARCHAR(10) NOT NULL DEFAULT 'pending'"
    )


async def _add_column_if_missing(conn, table: str, column: str, ddl: str) -> bool:  # noqa: ANN001
    """The migration transaction serializes concurrent schema changes."""
    rows = await conn.execute(text(f"PRAGMA table_info({table})"))
    names = {row[1] for row in rows.fetchall()}
    if not names or column in names:
        return False
    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    return True


async def _patch_document_collection(conn) -> None:  # noqa: ANN001
    """Add documents.collection_id to databases that predate collections.

    This lives in ``init_db`` rather than only ``ensure_schema`` because
    the CLI and the eval/smoke scripts call ``init_db`` directly. The
    column is selected by every ORM query on Document, so without this a
    pre-collections database fails with "no such column" on any command.

    The index is created unconditionally: a run that died between the
    ALTER and the CREATE INDEX must heal on the next start.
    """
    await _add_column_if_missing(conn, "documents", "collection_id", "VARCHAR(36)")
    rows = await conn.execute(text("PRAGMA table_info(documents)"))
    if not {row[1] for row in rows.fetchall()}:
        return  # documents table does not exist yet; create_all made it
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_documents_collection_id "
            "ON documents (collection_id)"
        )
    )
