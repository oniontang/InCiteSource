from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.bindguard import enforce_bind_host
from app.api.schemas import (
    CollectionIn,
    CollectionPatch,
    AssignIn,
    RestoreBaselineIn,
    NoteIn,
    IngestNoteIn,
    EndpointIn,
    OcrEndpointIn,
    BenchIn,
    RunIn,
    NoteUpdateIn,
    NoteRetractIn,
)
from app.curation.issues import compute_doc_stats
from app.ingest.validate import friendly_ingest_error as _friendly_ingest_error
from app.api.routes import routers
from app.api.lifespan import lifespan
from app.api.middleware import HostOriginGuardMiddleware


# A child ingest that never returns would otherwise leave the upload record
# stuck at "indexing" forever and leak the child process. Cap the wait so a
# hung parse (deadlocked pypdfium2, an OCR endpoint that never answers, a
# runaway loop) becomes a recoverable "failed" the user can re-upload.
_INGEST_TIMEOUT_S = 30 * 60


async def _communicate_with_timeout(process) -> tuple[bytes, bytes]:
    """``await process.communicate()`` that cannot hang the upload forever.

    A child ingest that never exits (deadlocked parser, an OCR endpoint that
    stops answering mid-parse, a runaway loop) would otherwise keep the upload
    record at "indexing" indefinitely and leak the child. We wait up to
    ``_INGEST_TIMEOUT_S``; on timeout we kill the child and raise so the
    caller's ``except`` marks the record "failed" (a recoverable state — the
    user can re-upload). Cancellation (server shutdown or task cancel) also
    kills the child before propagating so no orphan process is left behind.
    """
    try:
        return await asyncio.wait_for(
            process.communicate(), timeout=_INGEST_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        process.kill()
        try:
            await process.communicate()
        except Exception:
            pass
        raise RuntimeError(
            f"解析超时（超过 {_INGEST_TIMEOUT_S // 60} 分钟未完成）。"
            "文件可能损坏或 OCR 服务无响应；请点「重新上传」重试，"
            "或到「设置 → OCR 端点」点「测试」确认服务可用。"
        )
    except asyncio.CancelledError:
        process.kill()
        try:
            await process.communicate()
        except Exception:
            pass
        raise


def default_web_dir() -> Path | None:
    """Prefer a local dev build, then the dist shipped inside the package."""
    candidates = (
        Path("web/dist"),
        Path(__file__).resolve().parent / "web_dist",
    )
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return None


def create_app(db_path: Path, data_dir: Path | None = None, web_dir: Path | None = None) -> FastAPI:
    app = FastAPI(
        title="InCiteSource API",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(HostOriginGuardMiddleware)
    app.state.db_path = db_path
    app.state.data_dir = data_dir or db_path.parent
    app.state.web_dir = web_dir
    app.state.search_engine = None
    # Strong references to the short-lived tasks that start the ingest queue.
    # Job state itself lives in the ``ingest_jobs`` table, not in memory, so
    # a restart no longer loses a running upload.
    app.state.upload_tasks = set()
    # Same reason as uploads: the run loop is a detached task, and dropping
    # the reference would let Python garbage-collect it mid-run.
    app.state.run_tasks = set()

    for router in routers:
        app.include_router(router)

    # ── static frontend (built bundle) ──
    if web_dir is not None and (web_dir / "index.html").exists():
        if (web_dir / "assets").is_dir():
            app.mount(
                "/assets",
                StaticFiles(directory=web_dir / "assets"),
                name="assets",
            )

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str) -> Response:
            web_root = web_dir.resolve()
            candidate = (web_dir / full_path).resolve()
            if full_path and candidate.is_file() and candidate.is_relative_to(web_root):
                return FileResponse(candidate)
            # index.html fallback: a stale cached copy of an API path (served
            # before the backend had that route) would shadow the real route,
            # so the fallback must never be cacheable.
            return FileResponse(
                web_dir / "index.html",
                headers={"Cache-Control": "no-store"},
            )

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="incite-web")
    parser.add_argument("--db", default="data/incite.db")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8791)
    parser.add_argument(
        "--web-dir",
        default=None,
        help=(
            "static frontend directory; default: web/dist when present, "
            "otherwise the web_dist shipped inside the package; pass an "
            "empty string to serve the API only"
        ),
    )
    args = parser.parse_args(argv)

    enforce_bind_host(args.host)

    import uvicorn

    db_path = Path(args.db)
    if not db_path.exists():
        raise SystemExit(
            f"database not found: {db_path}\n"
            "Run `python -m app.cli init` first, or double-click start-web.bat "
            "(it initializes an empty library on first launch)."
        )
    if args.web_dir is None:
        web_dir = default_web_dir()
    else:
        web_dir = Path(args.web_dir) if args.web_dir else None
    app = create_app(db_path, Path(args.data_dir) if args.data_dir else None, web_dir)
    print(f"InCiteSource web: http://{args.host}:{args.port}")
    print(f"database: {db_path}")
    print("Ctrl+C to stop.")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
