"""Record external tool calls and replay duplicate results."""

from __future__ import annotations

import functools
import time
from typing import Any

from app.agent import external as _external
from app.agent.call_guard import REPLAY_NOTE, guard_for
from app.mcp import runtime
from app.mcp.runtime import _bridge


def observed(fn):
    """Record one MCP tool call in the connection's console run.

    The run is opened on the first observed call (or by ``run_start``) and
    every call appends ``tool_call`` + ``tool_result`` steps, the same shape
    the built-in loop writes. Recording is best-effort: a broken console
    write must never fail the retrieval the agent actually asked for.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        if _bridge() is not None:
            # In-process console call: the runner records the steps itself.
            return await fn(*args, **kwargs)
        ctx = kwargs.get("ctx")
        session_id = runtime._session_id(ctx)
        if not session_id:
            # In-process tool calls (tests, nested use) have no connection
            # identity, so there is nothing to attribute the call to.
            return await fn(*args, **kwargs)
        client = runtime._client_name(ctx)
        call_args = {key: value for key, value in kwargs.items() if key != "ctx"}
        settings = runtime.get_settings()
        # Open the run *before* the tool body: the body stamps task_id on its
        # activity rows, and the run owns the task the call belongs to.
        try:
            await _external.ensure_run(
                settings,
                session_id=session_id,
                client=client,
                tool=fn.__name__,
                args=call_args,
            )
        except Exception:
            pass
        guard = guard_for(
            str(settings.incite_db_path), session_id, max_entries=64
        )
        replay = guard.replay(fn.__name__, call_args)
        if replay is not None:
            # Same policy as the built-in loop: the call still appears in the
            # console timeline, but the tool does not run a second time.
            replay["note"] = REPLAY_NOTE
            try:
                await _external.record_call(
                    settings,
                    session_id=session_id,
                    client=client,
                    tool=fn.__name__,
                    args=call_args,
                    result=replay,
                    elapsed_ms=0,
                )
            except Exception:
                pass
            return replay

        started = time.monotonic()
        try:
            result = await fn(*args, **kwargs)
        except Exception as exc:
            try:
                await _external.record_call(
                    settings,
                    session_id=session_id,
                    client=client,
                    tool=fn.__name__,
                    args=call_args,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception:
                pass
            raise
        guard.remember(fn.__name__, call_args, result)
        try:
            await _external.record_call(
                settings,
                session_id=session_id,
                client=client,
                tool=fn.__name__,
                args=call_args,
                result=result,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception:
            pass
        return result

    return wrapper
