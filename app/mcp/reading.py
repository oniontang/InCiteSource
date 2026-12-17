"""MCP reading tools."""

from __future__ import annotations

from mcp.server.mcpserver import Context, Image
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from app.activity import errata as _errata
from app.activity import events as _events
from app.index import resources as _resources
from app.index.sections import read_section as _read_section
from app.mcp import runtime
from app.mcp.runtime import (
    _bridge,
    _log_session_id,
    _task_id_for,
    _session,
    _with_db,
    _tool_error,
)
from app.mcp.observation import observed


@observed
async def read_section(
    doc_id: str,
    node_id: str,
    max_chars: int = 8000,
    cursor: int = 0,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> dict:
    """Read a whole section by node_id, with citation metadata.

    Pass actor_agent (your name) and task_id so the read is logged —
    the log answers "which agent used which material under which task".
    Long sections come back in pages: ``max_chars`` caps how much text one
    call returns (default 8000, clamped to 500–20000), and ``cursor`` says
    where to start (default 0). When the response's ``next_cursor`` is not
    null, there is more text — call again with ``cursor=next_cursor``.
    The response includes any confirmed errata for this section. Copy
    node_id from search/get_toc rather than building it from a section
    number; a guessed number is resolved to its parent section when no
    node exists (the response then carries ``resolved_from``).
    When ``citation_confidence`` is "low" (page-range fallback) the content
    may be incomplete: check it against the original page range before
    citing, and reread a neighbouring node if needed. Cite
    ``pdf_page_start`` / ``pdf_page_end`` (1-based PDF pages);
    ``printed_page_start`` / ``printed_page_end`` are null when no printed
    page label is stored.
    """
    if not (doc_id or "").strip() or not (node_id or "").strip():
        raise ToolError("doc_id 和 node_id 都不能为空")
    max_chars = max(500, min(int(max_chars or 8000), 20000))
    cursor = max(0, int(cursor or 0))
    async with _session() as db:
        try:
            result = await _read_section(
                db,
                doc_id,
                node_id=node_id,
                max_chars=max_chars,
                cursor=cursor,
                reader_agent=actor_agent or None,
                task_id=await _task_id_for(
                    db, ctx, task_id, f"读取 {doc_id} · {node_id}"
                ),
                session_id=_log_session_id(ctx),
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        errata = await _errata.errata_for_chunks(
            db, doc_id, result.get("chunk_ids", []), [result.get("node_id") or node_id]
        )
        chunks = result.get("chunks") or []
        if chunks:
            # Bind each figure to the chunk that covers it, so an external
            # agent sees the picture handle next to the text it recalls.
            for chunk in chunks:
                chunk["doc_id"] = doc_id
            try:
                await _resources.attach_resources(db, chunks)
            except Exception:
                pass  # resource refs are an aid, never a reason a read fails
            section_resources: list[dict] = []
            seen: set[tuple[str, str]] = set()
            for chunk in chunks:
                chunk["figures"] = _resources.figures_of(chunk)
                for ref in chunk.get("resources") or []:
                    key = (ref.get("type") or "", ref.get("resource_id") or "")
                    if key in seen:
                        continue
                    seen.add(key)
                    section_resources.append(ref)
            result["resources"] = section_resources[:12]
        else:
            try:
                await _resources.attach_resources(db, [result])
            except Exception:
                pass
            result["figures"] = _resources.figures_of(result)
        await db.commit()
    if errata:
        result["errata"] = [
            _errata.erratum_out(erratum) for erratum in errata
        ]
    return result


@observed
async def list_resources(
    doc_id: str,
    page_start: int | None = None,
    page_end: int | None = None,
    type: str = "",
    query: str = "",
    limit: int = 50,
    ctx: Context | None = None,
) -> dict:
    """List a document's tables and figures as lightweight handles.

    Use this when you need a table or figure without running a text search:
    filter by ``type`` ("table" / "figure"), by 0-based page range, or by a
    caption substring in ``query`` (``"表1"`` / ``"图3"``). Each handle
    carries ``resource_id``, ``type``, ``title``, ``page``, ``node_id``,
    ``has_content`` and ``has_image``. Fetch the payload with
    read_resource(); resource ids are opaque handles, so never parse them.
    """

    async def _run(db: AsyncSession) -> dict:
        try:
            return await _resources.list_resources(
                db,
                doc_id,
                page_start=page_start,
                page_end=page_end,
                type_=type,
                query=query,
                limit=limit,
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc

    return await _with_db(_run)


@observed
async def read_resource(
    doc_id: str,
    resource_id: str,
    include_image: bool = False,
    actor_agent: str = "",
    task_id: str = "",
    ctx: Context | None = None,
) -> list[dict | Image]:
    """Fetch one table or figure by resource_id.

    A table comes back as a rectangular Markdown grid (merged OCR cells are
    expanded). A figure returns its caption and metadata; pass
    ``include_image=True`` to also receive the image as MCP image content.
    Pass actor_agent (your name) and task_id to log the read. ``page`` is
    0-based and matches the page ranges in search/read_section citations.
    """
    async with _session() as db:
        try:
            payload, image_path = await _resources.get_resource(
                db, doc_id, resource_id
            )
        except ValueError as exc:
            raise _tool_error(exc) from exc
        if actor_agent:
            try:
                await _events.activity_write(
                    db,
                    "read",
                    actor_agent,
                    task_id=await _task_id_for(
                        db, ctx, task_id, f"读取资源 {doc_id} · {resource_id}"
                    ),
                    doc_id=doc_id,
                    node_id=payload.get("node_id"),
                    session_id=_log_session_id(ctx),
                )
            except ValueError:
                # A bad task_id must not stop the read itself.
                pass
        await db.commit()

    content: list[dict | Image] = [payload]
    if include_image:
        meta = {
            "mime": _resources.image_mime(image_path or ""),
            "bytes": 0,
            "url": f"/api/documents/{doc_id}/resources/{resource_id}/image",
        }
        payload["image_meta"] = meta
        if payload.get("type") != "figure":
            payload["image_include_error"] = "只有 figure 类型的资源可以取图"
        else:
            bridged = _bridge()
            root = (bridged.resources_root if bridged is not None else None) or (
                runtime.get_settings().resources_dir
            )
            safe = _resources.image_file(image_path, root)
            if safe is None:
                payload["image_include_error"] = "图片文件不可用或不在资源目录中"
            else:
                size = safe.stat().st_size
                meta["mime"] = _resources.image_mime(safe)
                meta["bytes"] = size
                if size > 4 * 1024 * 1024:
                    payload["image_include_error"] = "图片超过 4 MB，未发送给模型"
                else:
                    content.append(Image(path=safe))
    elif payload.get("type") == "figure":
        payload["hint"] = (
            "图不是引用证据；需要看图时调用 "
            f"read_resource(include_image=true) 读取 {resource_id}"
        )
    return content
