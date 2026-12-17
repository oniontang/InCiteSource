"""Register static document paths before the parameterized document reader."""

from . import (
    collections,
    uploads,
    overview,
    documents,
    curation,
    search,
    llm_logs,
    settings,
    tasks,
    notes,
    ocr,
    endpoints,
    bench,
    runs,
)

routers = (
    collections.router,
    uploads.router,
    overview.router,
    documents.router,
    curation.router,
    search.router,
    llm_logs.router,
    settings.router,
    tasks.router,
    notes.router,
    ocr.router,
    endpoints.router,
    bench.router,
    runs.router,
)
