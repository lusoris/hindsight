"""Async compatibility helpers.

CrewAI runs both synchronous callers and active async event loops. The
Hindsight client binds its aiohttp session to the event loop that first uses
it, and low-level APIs (``client.documents``, ``client.memory``) are async-only.

This module runs all Hindsight client operations on a dedicated worker thread
pool where each thread owns a persistent event loop, keeping every thread-local
client bound to one stable loop while allowing both sync and non-blocking async
callers.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import threading
from collections.abc import Callable
from typing import Any

# Limit on one call of a single client operation.
_CALL_TIMEOUT_SECONDS = 60

_thread_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
# Writes and long reads have workers of their own. Two saves that wait minutes for the server would
# hold both workers above, and every search behind them would run into the limit although the
# server is healthy. Reads shared a pool with the writes before, but a deep recall lists scopes
# first, so it still waited for the saves of other memories.
_write_thread_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
_long_read_thread_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
_thread_init_lock = threading.Lock()
_initialized_threads: set[int] = set()


def _ensure_thread_loop() -> asyncio.AbstractEventLoop:
    """Ensure the current worker thread has a persistent event loop and return it."""
    tid = threading.get_ident()
    if tid not in _initialized_threads:
        with _thread_init_lock:
            if tid not in _initialized_threads:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                _initialized_threads.add(tid)
    return asyncio.get_event_loop()


def _invoke_on_thread_loop(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Execute ``fn`` on the worker thread and drive any returned awaitable on its persistent loop."""
    loop = _ensure_thread_loop()
    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        return loop.run_until_complete(result)
    return result


def call_sync(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a sync or async Hindsight client callable on the persistent-loop worker pool."""
    future = _thread_pool.submit(_invoke_on_thread_loop, fn, *args, **kwargs)
    try:
        return future.result(timeout=_CALL_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError:
        # A call still queued behind others must not run after its caller got an error.
        # ``call_async`` needs no such step: ``wait_for`` cancels the future it wraps.
        future.cancel()
        raise


async def call_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Await a sync or async Hindsight client callable without blocking the caller's event loop."""
    future = _thread_pool.submit(_invoke_on_thread_loop, fn, *args, **kwargs)
    return await asyncio.wait_for(asyncio.wrap_future(future), timeout=_CALL_TIMEOUT_SECONDS)


# Paging through a large bank, deleting it document by document, or a save whose facts an LLM
# extracts may well take longer than one call. Giving up on it would not stop the worker thread:
# the caller would get an error while its documents kept changing. The next three wait for the end,
# and ``fn`` has to bound each of its HTTP requests itself.
def call_sync_long_read(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a read of many pages like ``call_sync`` but wait until it ends."""
    return _long_read_thread_pool.submit(_invoke_on_thread_loop, fn, *args, **kwargs).result()


def call_sync_write(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a save or delete like ``call_sync`` but wait until it ends."""
    return _write_thread_pool.submit(_invoke_on_thread_loop, fn, *args, **kwargs).result()


async def call_async_write(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Await a save or delete like ``call_async`` but wait until it ends."""
    return await asyncio.wrap_future(_write_thread_pool.submit(_invoke_on_thread_loop, fn, *args, **kwargs))
