"""Indexes missing from partially upgraded libraries and fast repair probes."""

from sqlalchemy.ext.asyncio import AsyncConnection


async def ensure_indexes(conn: AsyncConnection) -> None:
    for table, column in (
        ("agent_notes", "issue_id"),
        ("agent_notes", "session_id"),
        ("agent_notes", "task_id"),
        ("agent_runs", "task_id"),
    ):
        await conn.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_{column} ON {table} ({column})"
        )
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_documents_missing_type ON documents (id) "
        "WHERE doc_type IS NULL OR doc_type = ''"
    )
