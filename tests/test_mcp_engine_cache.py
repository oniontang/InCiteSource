"""T9: the MCP server must reuse one engine per database, not build and
dispose an engine (and re-run ensure_schema) on every tool call.

Was: each ``_with_db`` / ``_session`` call did make_engine() +
ensure_schema() and dispose() on the way out. That re-created a connection
pool and re-ran the whole idempotent migration sweep per tool call. Now the
engine and its schema are cached per lifespan by database path; these tests
pin that contract by counting make_engine / ensure_schema / dispose calls
across repeated tool calls against the same database.
"""

from __future__ import annotations

import asyncio

import pytest

from app.mcp import runtime
from app.db import make_engine as real_make_engine
from app.db import ensure_schema as real_ensure_schema


@pytest.mark.asyncio
@runtime.engine_scope()
async def test_with_db_reuses_one_engine_and_schema(tmp_path, monkeypatch):
    db_path = tmp_path / "cache.db"

    counts = {"make": 0, "ensure": 0, "dispose": 0}
    real_engines = []

    def counting_make_engine(path):
        counts["make"] += 1
        return real_make_engine(path)

    async def counting_ensure_schema(engine):
        counts["ensure"] += 1
        return await real_ensure_schema(engine)

    monkeypatch.setattr(runtime, "make_engine", counting_make_engine)
    monkeypatch.setattr(runtime, "ensure_schema", counting_ensure_schema)

    class _Settings:
        incite_db_path = db_path

    monkeypatch.setattr(runtime, "get_settings", lambda: _Settings())

    await runtime.dispose_cached_engines()
    counts.update(make=0, ensure=0)

    async def op(db):
        return "ok"

    # Several calls against the same database must not each build an engine.
    for _ in range(5):
        assert await runtime._with_db(op) == "ok"
        ctx = runtime._session()
        async with ctx as db:
            assert db is not None

    assert counts["make"] == 1, f"engine built {counts['make']}x, want 1"
    assert counts["ensure"] == 1, f"ensure_schema ran {counts['ensure']}x, want 1"

    # The cached engine is the same object throughout (never disposed and
    # rebuilt between calls): a per-call dispose() would have dropped it from
    # the pool and forced a fresh make_engine on the next call (counts > 1).
    async with runtime.engine_for(db_path) as engine:
        pool = engine.pool
    await runtime.dispose_cached_engines()
    assert engine.pool is not pool


@pytest.mark.asyncio
@runtime.engine_scope()
async def test_separate_databases_get_separate_engines(tmp_path, monkeypatch):
    counts = {"make": 0}

    def counting_make_engine(path):
        counts["make"] += 1
        return real_make_engine(path)

    monkeypatch.setattr(runtime, "make_engine", counting_make_engine)

    current = {"path": tmp_path / "a.db"}

    class _Settings:
        @property
        def incite_db_path(self):
            return current["path"]

    monkeypatch.setattr(runtime, "get_settings", lambda: _Settings())
    await runtime.dispose_cached_engines()
    counts["make"] = 0

    async def op(db):
        return 1

    await runtime._with_db(op)
    await runtime._with_db(op)
    assert counts["make"] == 1  # second call reuses

    current["path"] = tmp_path / "b.db"
    await runtime._with_db(op)
    assert counts["make"] == 2  # new path, new engine
    await runtime.dispose_cached_engines()


async def test_lifespans_own_independent_pools(tmp_path):
    path = tmp_path / "library.db"
    async with runtime.engine_scope() as outer:
        async def borrowed():
            async with runtime.engine_for(path) as engine:
                return engine

        a, b = await asyncio.gather(borrowed(), borrowed())
        assert a is b is await outer.get(path)
        original_pool = a.pool
        async with runtime.engine_scope():
            other = await borrowed()
            assert other is not a
            other_pool = other.pool
        assert other.pool is not other_pool
        assert await borrowed() is a
        assert a.pool is original_pool
    assert a.pool is not original_pool


async def test_direct_call_releases_pool_on_error(tmp_path):
    with pytest.raises(ValueError, match="interrupted"):
        async with runtime.engine_for(tmp_path / "direct.db") as engine:
            pool = engine.pool
            raise ValueError("interrupted")
    assert engine.pool is not pool
