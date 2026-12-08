from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import select, text

from .config import get_settings
from .db import init_db, make_engine, session_factory
from .index.ask import ask_question
from .index.documents import (
    get_document,
    get_toc,
    list_documents,
    library_overview,
)
from .index.fts import search_chunks
from .index.sections import read_section
from .ingest.pipeline import ingest_path_result, set_engine
from .ingest.reindex import (
    backfill_all_images,
    backfill_document_images,
    reindex_all,
    reindex_document,
)
from .ingest.toc import validate_toc
from .models import Namespace, TocNode

DEFAULT_NAMESPACES = ["shared", "human"]


async def _init(args=None) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            for name in DEFAULT_NAMESPACES:
                if await db.get(Namespace, name) is None:
                    db.add(
                        Namespace(
                            id=name,
                            kind="shared" if name == "shared" else "agent",
                        )
                    )
            await db.commit()
        print("initialized")
        return 0
    finally:
        await engine.dispose()


async def _ingest(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    json_output = bool(getattr(args, "json", False))
    actor = getattr(args, "actor", None) or "human"
    try:
        force_ocr = getattr(args, "force_ocr", False)
        job_id = getattr(args, "job_id", None)
        if job_id:
            code = await _run_job(
                engine,
                settings,
                job_id,
                actor_override=getattr(args, "actor", None),
                quiet=json_output,
            )
            if json_output:
                # Re-read after the child-style run so a failure is reported
                # with the same payload as a success.
                from .ingest import jobs as jobs_mod

                job = await jobs_mod.get_job(engine, job_id)
                print(
                    json.dumps(
                        job or {"id": job_id, "status": "missing"},
                        ensure_ascii=False,
                    )
                )
            return code
        doc_id, parsed = await ingest_path_result(
            Path(args.path),
            namespace=args.namespace,
            doc_type=args.type,
            doc_date=args.date,
            settings=settings,
            image_mode=getattr(args, "image_mode", "structured"),
            force=getattr(args, "force", False) or force_ocr,
            force_ocr=force_ocr,
            title=getattr(args, "title", None),
        )
        note = (getattr(args, "ingest_note", "") or "").strip()
        if note and parsed:
            # Same rule as the job child: a duplicate keeps the existing note.
            from .index import activity as activity_mod

            async with session_factory(engine)() as db:
                await activity_mod.upsert_ingest_note(
                    db, doc_id, note, author=actor
                )
                await db.commit()
        if json_output:
            print(
                json.dumps(
                    {
                        "doc_id": doc_id,
                        "parsed": parsed,
                        "ingest_note": bool(note and parsed),
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(doc_id)
        return 0
    finally:
        await engine.dispose()


async def _run_job(
    engine,
    settings,
    job_id: str,
    *,
    actor_override: str | None = None,
    quiet: bool = False,
) -> int:
    """Run one durable ingest job end to end, then drain the queue.

    Called by the child process the ingest job layer spawns. Doing the
    post-processing here (collection, ingest note, near-duplicate hint) —
    rather than in the parent — is what makes the result survive a parent
    that exits: an MCP client connects per call, so the parent may be gone
    before OCR finishes.
    """
    from .index import activity as activity_mod
    from .index import collections as collections_mod
    from .index import similarity
    from .ingest import jobs as jobs_mod
    from .ingest.validate import friendly_ingest_error
    from .models import Document, IngestJob

    try:
        async with session_factory(engine)() as db:
            job = await db.get(IngestJob, job_id)
            if job is None:
                return 1
            # Snapshot the fields we need; the session closes below.
            image_mode = job.image_mode
            collection_id = job.collection_id
            ingest_note = job.ingest_note or ""
            # An explicit --actor on a manual re-run wins and is persisted, so
            # the 入库备注 author (and get_ingest) agree with who actually ran
            # it. The normal child passes the job's own actor, so this is a
            # no-op there.
            actor = actor_override or job.actor or "human"
            if actor_override and actor_override != (job.actor or "human"):
                job.actor = actor_override
                await db.commit()
            session_id = job.session_id
            namespace = job.namespace or "shared"
            title = job.title
            doc_type = job.doc_type
            doc_date = job.doc_date
            file_path = job.file_path
            prior_message = job.message or ""
    except Exception:
        return 1

    timeout_s = float(getattr(settings, "incite_ingest_timeout_s", 1800) or 1800)
    try:
        doc_id, parsed = await asyncio.wait_for(
            _ingest_with_heartbeat(
                engine, jobs_mod, Path(file_path), namespace, doc_type, doc_date,
                settings, image_mode, title, job_id,
            ),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        await jobs_mod.finish_job(
            engine,
            job_id,
            status="failed",
            error=f"解析超时（超过 {int(timeout_s // 60)} 分钟未完成）",
        )
        await jobs_mod.pump(engine)
        return 1
    except Exception as exc:  # noqa: BLE001
        await jobs_mod.finish_job(
            engine, job_id, status="failed", error=friendly_ingest_error(str(exc))
        )
        await jobs_mod.pump(engine)
        return 1

    # ── post-processing: collection, ingest note, near-duplicate hint ──
    try:
        async with session_factory(engine)() as db:
            doc = await db.get(Document, doc_id)
            if doc is None:
                raise RuntimeError("入库后找不到文档")
            message = prior_message
            if collection_id and doc.collection_id is None:
                try:
                    await collections_mod.assign_documents(db, [doc_id], collection_id)
                    await db.commit()
                except ValueError as exc:
                    await db.rollback()
                    message = (message + "；" if message else "") + f"分区不存在：{exc}"
            if parsed and ingest_note.strip():
                await activity_mod.upsert_ingest_note(
                    db, doc_id, ingest_note, author=actor, session_id=session_id
                )
                await db.commit()
            # Near-duplicate hint: best effort, never blocks the job.
            similar: list[dict] = []
            try:
                await similarity.ensure_fingerprint(db, doc)
                similar = await _similar_for(db, doc, similarity)
                # Commit before the terminal job write, which opens its own
                # connection: an uncommitted fingerprint here would hold the
                # SQLite write lock and make that write fail as "locked".
                await db.commit()
            except Exception:
                await db.rollback()
            if not parsed:
                message = message or "库中已有相同文件，未重复入库"
        # The session is closed above; write the terminal job state on a
        # fresh connection so an open SQLite write lock cannot block it.
        await jobs_mod.finish_job(
            engine,
            job_id,
            status="ready" if parsed else "duplicate",
            doc_id=doc_id,
            message=message,
            similar=similar,
            post_processed=True,
        )
    except Exception as exc:  # noqa: BLE001
        await jobs_mod.finish_job(
            engine, job_id, status="failed", error=friendly_ingest_error(str(exc))
        )
        await jobs_mod.pump(engine)
        return 1

    await jobs_mod.pump(engine)
    if not quiet:
        print(doc_id)
    return 0


async def _ingest_with_heartbeat(
    engine, jobs_mod, path, namespace, doc_type, doc_date, settings,
    image_mode, title, job_id,
):
    """Run the parse while a background task keeps the job heartbeat fresh."""
    from .ingest.pipeline import ingest_path_result

    async def _beat() -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await jobs_mod.heartbeat(engine, job_id)
            except Exception:
                pass

    beat = asyncio.create_task(_beat())
    try:
        return await ingest_path_result(
            path,
            namespace=namespace,
            doc_type=doc_type,
            doc_date=doc_date,
            settings=settings,
            image_mode=image_mode,
            title=title,
        )
    finally:
        beat.cancel()
        try:
            await beat
        except (asyncio.CancelledError, Exception):
            pass


async def _similar_for(db, doc, similarity) -> list[dict]:
    from sqlalchemy import select

    from .models import Document

    candidates = (
        (
            await db.execute(
                select(Document)
                .where(
                    Document.namespace_id == doc.namespace_id,
                    Document.id != doc.id,
                    Document.status == "ready",
                )
                .order_by(Document.updated_at.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    # Candidates ingested before the column existed may lack a fingerprint;
    # fill those we are about to compare so the hint is not silently empty.
    for row in candidates:
        if not row.simhash:
            try:
                await similarity.ensure_fingerprint(db, row)
            except Exception:
                pass
    return similarity.similar_to(
        title=doc.title,
        body=await similarity.body_head(db, doc.id),
        simhash=doc.simhash,
        candidates=[
            {"doc_id": row.id, "title": row.title, "simhash": row.simhash}
            for row in candidates
        ],
    )


async def _stats(args=None) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            docs = (await db.execute(text("select count(*) from documents"))).scalar()
            tocs = (await db.execute(text("select count(*) from toc_nodes"))).scalar()
            chunks = (await db.execute(text("select count(*) from chunks"))).scalar()
        print(f"documents: {docs}")
        print(f"toc_nodes: {tocs}")
        print(f"chunks: {chunks}")
        return 0
    finally:
        await engine.dispose()


async def _overview(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            data = await library_overview(db)
        if getattr(args, "json", False):
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"documents: {data['documents']}")
            print(f"toc_nodes: {data['toc_nodes']}")
            print(f"chunks: {data['chunks']}")
            print(f"types: {data['doc_types']}")
            for doc in data["recent"]:
                print(
                    f"  {doc['doc_id']}  {doc['status']}  {doc['title']}"
                )
        return 0
    finally:
        await engine.dispose()


async def _docs(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            documents = await list_documents(
                db,
                query=args.query,
                doc_type=args.type,
                limit=args.limit,
            )
        if getattr(args, "json", False):
            print(json.dumps(documents, ensure_ascii=False, indent=2))
        else:
            for doc in documents:
                summary = (doc.get("summary") or "")[:80]
                print(
                    f"{doc['doc_id']}\t{doc['status']}\t"
                    f"{doc['doc_type'] or '-'}\t{doc['title']}\t{summary}"
                )
        return 0
    finally:
        await engine.dispose()


async def _doc(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            document = await get_document(db, args.doc_id)
        if getattr(args, "json", False):
            print(json.dumps(document, ensure_ascii=False, indent=2))
            return 0
        print(f"{document['title']}  ({document['doc_id']})")
        print(
            f"status: {document['status']}; pages: {document['page_count']}; "
            f"toc: {document['toc_nodes']}; chunks: {document['chunks']}"
        )
        print(f"summary: {document['summary'] or ''}")
        print(f"keywords: {document['keywords'] or ''}")
        for root in document["toc_roots"]:
            pages = (
                f"{root['page_start']}-{root['page_end']}"
                if root["page_start"] is not None
                else "?"
            )
            print(
                f"  {root['heading_num'] or ''} {root['title']} "
                f"pages {pages}"
            )
        return 0
    finally:
        await engine.dispose()


async def _toc(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        if getattr(args, "json", False):
            async with session_factory(engine)() as db:
                data = await get_toc(
                    db, args.doc_id, depth=getattr(args, "depth", 2)
                )
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        async with session_factory(engine)() as db:
            rows = (
                await db.execute(
                    select(TocNode)
                    .where(TocNode.doc_id == args.doc_id)
                    .order_by(TocNode.id)
                )
            ).scalars().all()
        if not rows:
            print("no TOC for this document")
            return 1

        by_parent: dict[str | None, list[TocNode]] = {}
        for node in rows:
            by_parent.setdefault(node.parent_id, []).append(node)
        known = {node.node_id for node in rows}
        roots = [
            node
            for node in rows
            if node.parent_id is None or node.parent_id not in known
        ]

        def emit(node: TocNode, depth: int) -> None:
            indent = "  " * depth
            pages = (
                f"{node.page_start}-{node.page_end}"
                if node.page_start is not None
                else "?"
            )
            print(
                f"{indent}{node.node_id} [{node.level}] {node.title} "
                f"pages {pages} ({node.source})"
            )
            # Stored order is the tree's own reading order (rows come ordered
            # by id); re-sorting by page here scrambles siblings whenever one
            # page mapping is off.
            for child in by_parent.get(node.node_id, []):
                emit(child, depth + 1)

        for root in roots:
            emit(root, 0)

        issues = validate_toc(rows)
        errors = sum(1 for issue in issues if issue.severity == "error")
        warnings = sum(1 for issue in issues if issue.severity == "warning")
        print(f"\nvalidation: errors={errors} warnings={warnings}")
        for issue in issues[:8]:
            print(f"  {issue.severity}: {issue.message}")
        return 0
    finally:
        await engine.dispose()


async def _search(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            hits = await search_chunks(db, args.query, top_k=args.top)
        if getattr(args, "json", False):
            print(json.dumps(hits, ensure_ascii=False, indent=2))
            return 0
        for hit in hits:
            pages = (
                f"{hit['page_start']}-{hit['page_end']}"
                if hit.get("page_start") is not None
                else "?"
            )
            print(
                f"{hit.get('score', 0):.6f}\t"
                f"{hit.get('match_type', '')}\t"
                f"chunk={hit.get('chunk_id')}\tnode={hit.get('node_id')}\t"
                f"pages={pages}\t{hit.get('heading_path', '')}\t"
                f"{hit.get('snippet', '')}"
            )
        return 0
    finally:
        await engine.dispose()


async def _read(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            result = await read_section(
                db,
                args.doc_id,
                node_id=args.node,
                max_chars=args.max_chars,
                cursor=args.cursor,
            )
        if getattr(args, "json", False):
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        pages = (
            f"{result['page_start']}-{result['page_end']}"
            if result.get("page_start") is not None
            else "?"
        )
        print(f"# {result['heading_path']}")
        print(f"pages: {pages}; chunks: {result['chunk_ids']}")
        print()
        print(result["content"])
        if result.get("next_cursor") is not None:
            print(f"\n[next_cursor={result['next_cursor']}]")
        return 0
    finally:
        await engine.dispose()


async def _ask(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            result = await ask_question(
                db,
                args.question,
                doc_ids=args.doc_id,
                top_k=args.top,
                max_chars=args.max_chars,
            )
        if getattr(args, "json", False):
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["answer"] else 1
        if not result["answer"]:
            print(result["hint"])
            return 1
        print(result["answer"])
        print("\n来源：")
        for index, citation in enumerate(result["citations"], 1):
            # ask 返回的 page_start/page_end 是 0-based 内部页；
            # 面向用户必须打印 1-based 的 PDF 物理页（与 read_section 一致）。
            start = citation.get("pdf_page_start")
            end = citation.get("pdf_page_end")
            pages = f"{start}-{end}" if start is not None else "?"
            print(
                f"[{index}] {citation['doc_title']} › "
                f"{citation['heading_path']}（PDF p.{pages}）"
            )
        return 0
    finally:
        await engine.dispose()


async def _reindex(args) -> int:
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        if args.all_docs:
            ids = await reindex_all(settings)
        elif args.doc_id:
            ids = [await reindex_document(args.doc_id, settings)]
        else:
            print("specify a doc_id or --all")
            return 2
        for doc_id in ids:
            print(doc_id)
        return 0
    finally:
        await engine.dispose()


async def _backfill_simhash(args) -> int:
    """Fill ``documents.simhash`` for documents ingested before it existed.

    Near-duplicate hints read this column; rows without it fall back to an
    on-demand fingerprint, but precomputing once keeps ingest fast.
    """
    from sqlalchemy import select

    from .index import similarity
    from .models import Document

    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    try:
        async with session_factory(engine)() as db:
            stmt = select(Document).where(Document.simhash.is_(None))
            if not args.all_docs:
                stmt = stmt.where(Document.status == "ready")
            docs = (await db.execute(stmt)).scalars().all()
            filled = 0
            for doc in docs:
                value = await similarity.ensure_fingerprint(db, doc)
                if value and doc.simhash == value:
                    filled += 1
            await db.commit()
        print(f"filled {filled} / {len(docs)}")
        return 0
    finally:
        await engine.dispose()


async def _images(args) -> int:
    """Download figure images an earlier ingest failed to fetch."""
    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        if args.all_docs:
            results = await backfill_all_images(settings)
        elif args.doc_id:
            results = [await backfill_document_images(args.doc_id, settings)]
        else:
            print("specify a doc_id or --all")
            return 2
        for result in results:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    finally:
        await engine.dispose()


async def _collections(args) -> int:
    """List, suggest or seed the library's topic collections.

    ``suggest``/``apply`` exist because a fresh library has no collections
    at all: every document is "unfiled", `collection=` filters match
    nothing, and the whole topic axis is dead weight. The grouping is by
    document designation family and is reversible from the Web UI.
    """
    from .index.collections import (
        apply_suggestions,
        list_collections,
        suggest_collections,
        unassigned_doc_count,
    )

    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            if args.action == "list":
                rows = await list_collections(db)
                unassigned = await unassigned_doc_count(db)
                if args.json:
                    print(json.dumps(
                        {"collections": rows, "unassigned": unassigned},
                        ensure_ascii=False, indent=2,
                    ))
                else:
                    for row in rows:
                        print(
                            f"{row['doc_count']:4}  {row['name']}"
                            f"{'  — ' + row['description'] if row['description'] else ''}"
                        )
                    print(f"{unassigned} unfiled")
                return 0
            if args.action == "suggest":
                groups = await suggest_collections(db)
                if args.json:
                    print(json.dumps(groups, ensure_ascii=False, indent=2))
                else:
                    for group in groups:
                        print(f"{len(group['doc_ids']):4}  {group['name']}")
                    print(f"{len(groups)} proposed collection(s)")
                return 0
            if args.action == "apply":
                result = await apply_suggestions(db)
                await db.commit()
                print(json.dumps(result, ensure_ascii=False))
                return 0
        print(f"unknown action: {args.action}")
        return 2
    finally:
        await engine.dispose()


async def _provenance(args) -> int:
    """Backfill or print ingest provenance."""
    from .ingest.provenance import backfill_runs, run_out

    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            if args.backfill:
                result = await backfill_runs(db, settings, overwrite=args.overwrite)
                print(json.dumps(result, ensure_ascii=False))
                return 0
            from sqlalchemy import desc

            from .models import IngestRun

            stmt = select(IngestRun).order_by(desc(IngestRun.id))
            if args.doc_id:
                stmt = stmt.where(IngestRun.doc_id == args.doc_id)
            rows = (await db.execute(stmt.limit(args.limit))).scalars().all()
            for row in rows:
                if args.json:
                    print(json.dumps(run_out(row), ensure_ascii=False))
                else:
                    print(
                        f"{row.doc_id[:8]} {row.recorded_by:8} "
                        f"ocr={row.ocr_provider or '-':7} "
                        f"llm={row.llm_outcome or '-':11} "
                        f"toc={row.toc_source or '-':14} "
                        f"nodes={row.node_count if row.node_count is not None else '-'}"
                    )
            return 0
    finally:
        await engine.dispose()


async def _toc_review(args) -> int:
    """纲目复审：locate nodes whose titles are off their declared pages.

    Dry run by default; ``--propose`` files the located ``set_page`` ops as
    one pending proposal (high-risk ops always wait for a human).
    """
    from .curation.dispatch import Dispatcher
    from .curation.ops import build_context
    from .ingest.toc_review import review_document
    from .models import Document

    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            if args.task:
                from .ingest.toc_review import consume_review_task

                try:
                    result = await consume_review_task(
                        db,
                        settings.incite_data_dir,
                        args.task,
                        limit=args.limit,
                        window=args.window,
                    )
                except (LookupError, ValueError) as exc:
                    await db.rollback()
                    print(str(exc))
                    return 1
                await db.commit()
                if args.json:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                    return 0
                if result.get("skipped"):
                    print(f"task {args.task}: {result['skipped']}")
                    return 0
                report = result["report"]
                print(
                    f"工单 {args.task} → {result['title'][:50]}: "
                    f"checked {report['checked']}, proposed {len(report['proposed'])}, "
                    f"ambiguous {len(report['ambiguous'])}, "
                    f"unlocatable {len(report['unlocatable'])}"
                )
                if result.get("proposal"):
                    proposal = result["proposal"]
                    print(
                        f"proposal {proposal['proposal_id']} filed: "
                        f"pending {proposal['pending_ops']} / dropped {proposal['dropped_ops']}"
                    )
                return 0
            if not args.doc_id:
                print("需要 doc_id，或用 --task <id> 消费纲目复审工单")
                return 2
            doc = await db.get(Document, args.doc_id)
            if doc is None:
                print(f"document not found: {args.doc_id}")
                return 2
            ctx = await build_context(db, doc, settings.incite_data_dir)
            report = await review_document(
                db, doc, ctx.pages, limit=args.limit, window=args.window
            )
            proposal = None
            if args.propose and report["proposed"]:
                dispatcher = Dispatcher(
                    db, settings.incite_data_dir, doc.id
                )
                proposal = await dispatcher.propose_ops(
                    [entry["op"] for entry in report["proposed"]],
                    rationale="纲目复审：节点标题不在声明页，按页内定位修正",
                )
                await db.commit()
        if args.json:
            print(json.dumps({**report, "proposal": proposal}, ensure_ascii=False, indent=2))
            return 0
        if report["checked"] == 0:
            print("no cached pages to review against (nothing checked)")
            return 0
        print(
            f"{doc.title[:50]}: checked {report['checked']}, "
            f"ok {report['ok']}, proposed {len(report['proposed'])}, "
            f"ambiguous {len(report['ambiguous'])}, "
            f"unlocatable {len(report['unlocatable'])}, "
            f"skipped {report['skipped']}"
        )
        for entry in report["proposed"]:
            print(
                f"  FIX {entry['node_id']}: {entry['title'][:40]} "
                f"pages {entry['declared'][0]}-{entry['declared'][1]} → {entry['found']}"
            )
        for entry in report["ambiguous"]:
            print(f"  ?   {entry['node_id']}: {entry['title'][:40]} hits {entry['hits']}")
        if proposal:
            print(
                f"proposal {proposal['proposal_id']} filed: "
                f"pending {proposal['pending_ops']} / dropped {proposal['dropped_ops']}"
            )
        return 0
    finally:
        await engine.dispose()


async def _baseline(args) -> int:
    """Create, list or restore document baselines (ADR-0002 §4)."""
    from .curation import baselines as baselines_mod
    from .models import Document

    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            if args.action == "create":
                if args.all_docs:
                    ids = (await db.execute(select(Document.id))).scalars().all()
                elif args.doc_id:
                    ids = [args.doc_id]
                else:
                    print("specify a doc_id or --all")
                    return 2
                created = skipped = 0
                for doc_id in ids:
                    try:
                        row = await baselines_mod.create_baseline(
                            db, doc_id, args.reason, overwrite=args.overwrite
                        )
                    except ValueError as exc:
                        print(f"{doc_id}: {exc}")
                        continue
                    if row is None:
                        skipped += 1
                    else:
                        created += 1
                        print(
                            f"{doc_id}\tbaseline {row.id}\t"
                            f"{row.node_count} nodes / {row.chunk_count} chunks"
                        )
                await db.commit()
                print(f"created {created}, already present {skipped}")
                return 0

            if args.action == "list":
                if args.doc_id:
                    rows = (
                        (
                            await db.execute(
                                select(baselines_mod.DocBaseline)
                                .where(baselines_mod.DocBaseline.doc_id == args.doc_id)
                                .order_by(baselines_mod.DocBaseline.id.desc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                else:
                    rows = (
                        (
                            await db.execute(
                                select(baselines_mod.DocBaseline).order_by(
                                    baselines_mod.DocBaseline.id.desc()
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                for row in rows:
                    print(
                        f"{row.id}\t{row.doc_id[:8]}\t{row.reason}\t"
                        f"{row.node_count}/{row.chunk_count}\t{row.created_at}"
                    )
                print(f"{len(rows)} baseline(s)")
                return 0

            if args.action == "restore":
                if args.all_docs:
                    ids = (await db.execute(select(Document.id))).scalars().all()
                elif args.doc_id:
                    ids = [args.doc_id]
                else:
                    print("specify a doc_id or --all")
                    return 2
                failures = 0
                for doc_id in ids:
                    try:
                        result = await baselines_mod.restore_baseline(
                            db, doc_id, force=args.force
                        )
                    except (ValueError, LookupError) as exc:
                        await db.rollback()
                        print(f"{doc_id}: {exc}")
                        failures += 1
                        continue
                    await db.commit()
                    print(json.dumps(result, ensure_ascii=False))
                return 1 if failures else 0

        print(f"unknown action: {args.action}")
        return 2
    finally:
        await engine.dispose()


async def _anchor_ids(args) -> int:
    """Rewrite positional node ids to content anchors (ADR-0002 §6.3)."""
    from .curation.migrate import anchor_all, anchor_document

    settings = get_settings()
    engine = make_engine(settings.incite_db_path)
    await init_db(engine)
    set_engine(engine)
    try:
        async with session_factory(engine)() as db:
            if args.all_docs:
                results = await anchor_all(db)
            elif args.doc_id:
                results = [await anchor_document(db, args.doc_id)]
                await db.commit()
            else:
                print("specify a doc_id or --all")
                return 2
        for result in results:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="incite")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create database and default namespaces")

    ingest = sub.add_parser("ingest", help="ingest one file")
    ingest.add_argument("path")
    ingest.add_argument("--namespace", default="shared")
    ingest.add_argument("--type", default=None)
    ingest.add_argument("--date", default=None)
    # A caller-supplied title overrides the filename stem (PDF metadata is
    # often empty and a filename is a poor title for screenshots).
    ingest.add_argument("--title", default=None)
    # 入库备注 (optional) and its author. Web and MCP store the same fields
    # on their ingest job; the CLI writes them after a successful parse. The
    # author defaults to "human"; with --job-id an omitted --actor keeps the
    # actor already recorded on the job.
    ingest.add_argument("--ingest-note", default="")
    ingest.add_argument("--actor", default=None)
    # Set by the ingest job layer: run the whole job (parse + collection +
    # note + near-duplicate hint) and write its terminal state, then drain
    # the queue. Not meant to be typed by a human.
    ingest.add_argument("--job-id", default=None, help=argparse.SUPPRESS)
    # Images only: "structured" builds a TOC/figures, "text" keeps one flat
    # searchable text document. Non-image files ignore it.
    ingest.add_argument(
        "--image-mode", choices=["structured", "text"], default="structured"
    )
    ingest.add_argument(
        "--force",
        action="store_true",
        help="re-parse even if the same bytes are already in the library",
    )
    ingest.add_argument(
        "--force-ocr",
        action="store_true",
        help="skip the direct text layer and always run OCR (implies --force)",
    )
    # Print one JSON object instead of the bare doc id. With --job-id this is
    # the job payload (same shape as get_ingest); otherwise
    # {"doc_id", "parsed", "ingest_note"}.
    ingest.add_argument("--json", action="store_true")

    sub.add_parser("stats", help="show document/toc/chunk counts")

    prov = sub.add_parser("provenance", help="show or backfill ingest provenance")
    prov.add_argument("doc_id", nargs="?", default=None)
    prov.add_argument("--backfill", action="store_true", help="write missing rows")
    prov.add_argument(
        "--overwrite", action="store_true", help="with --backfill: redo every document"
    )
    prov.add_argument("--limit", type=int, default=200)
    prov.add_argument("--json", action="store_true")

    overview = sub.add_parser("overview", help="show InCiteSource overview")
    overview.add_argument("--json", action="store_true")

    docs = sub.add_parser("docs", help="list documents")
    docs.add_argument("--query", default="")
    docs.add_argument("--type", default="")
    docs.add_argument("--limit", type=int, default=20)
    docs.add_argument("--json", action="store_true")

    doc = sub.add_parser("doc", help="show one document")
    doc.add_argument("doc_id")
    doc.add_argument("--json", action="store_true")

    toc = sub.add_parser("toc", help="print a document TOC")
    toc.add_argument("doc_id")
    toc.add_argument("--depth", type=int, default=2)
    toc.add_argument("--json", action="store_true")

    search = sub.add_parser("search", help="BM25 search")
    search.add_argument("query")
    search.add_argument("--top", type=int, default=8)
    search.add_argument("--json", action="store_true", help="print full hit metadata")

    read = sub.add_parser("read", help="read a section by node id")
    read.add_argument("doc_id")
    read.add_argument("--node", required=True, help="TOC node id, e.g. doc:0082")
    read.add_argument("--max-chars", type=int, default=8000)
    read.add_argument("--cursor", type=int, default=0)
    read.add_argument("--json", action="store_true", help="print citation metadata")

    ask = sub.add_parser("ask", help="extractive answer with section citations")
    ask.add_argument("question")
    ask.add_argument("--doc-id", action="append", default=None)
    ask.add_argument("--top", type=int, default=3)
    ask.add_argument("--max-chars", type=int, default=1200)
    ask.add_argument("--json", action="store_true", help="print full answer metadata")

    reindex = sub.add_parser(
        "reindex", help="rebuild TOC/chunks/FTS from cached OCR (no OCR call)"
    )
    reindex.add_argument("doc_id", nargs="?")
    reindex.add_argument("--all", action="store_true", dest="all_docs")

    images = sub.add_parser(
        "images", help="re-download figure images missing from resources"
    )
    images.add_argument("doc_id", nargs="?")
    images.add_argument("--all", action="store_true", dest="all_docs")

    simhash = sub.add_parser(
        "backfill-simhash", help="compute near-duplicate fingerprints for old documents"
    )
    simhash.add_argument("--all", action="store_true", dest="all_docs")

    baseline = sub.add_parser(
        "baseline", help="create / list / restore pre-curator baselines"
    )
    baseline.add_argument("action", choices=["create", "list", "restore"])
    baseline.add_argument("--doc", default=None, dest="doc_id")
    baseline.add_argument("--all", action="store_true", dest="all_docs")
    baseline.add_argument(
        "--reason",
        default="manual",
        choices=["adoption", "pre_curator_write", "manual"],
    )
    baseline.add_argument(
        "--overwrite", action="store_true", help="create: rewrite an existing baseline"
    )
    baseline.add_argument(
        "--force", action="store_true", help="restore: allow a content-hash mismatch"
    )

    anchor = sub.add_parser(
        "anchor-ids", help="rewrite positional node ids to content anchors"
    )
    anchor.add_argument("doc_id", nargs="?")
    anchor.add_argument("--all", action="store_true", dest="all_docs")

    collections = sub.add_parser(
        "collections", help="list / suggest / seed topic collections"
    )
    collections.add_argument("action", choices=["list", "suggest", "apply"])
    collections.add_argument("--json", action="store_true")

    review = sub.add_parser(
        "toc-review",
        help="纲目复审：locate nodes whose titles are off their declared pages",
    )
    review.add_argument("doc_id", nargs="?")
    review.add_argument("--task", default=None, help="consume a gangmu-review task id")
    review.add_argument("--limit", type=int, default=20)
    review.add_argument("--window", type=int, default=10)
    review.add_argument(
        "--propose",
        action="store_true",
        help="file the located fixes as one pending proposal (set_page waits for a human)",
    )
    review.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    handlers = {
        "init": _init,
        "ingest": _ingest,
        "stats": _stats,
        "overview": _overview,
        "docs": _docs,
        "doc": _doc,
        "toc": _toc,
        "search": _search,
        "read": _read,
        "ask": _ask,
        "reindex": _reindex,
        "images": _images,
        "backfill-simhash": _backfill_simhash,
        "provenance": _provenance,
        "baseline": _baseline,
        "anchor-ids": _anchor_ids,
        "collections": _collections,
        "toc-review": _toc_review,
    }
    return asyncio.run(handlers[args.command](args))


if __name__ == "__main__":
    raise SystemExit(main())