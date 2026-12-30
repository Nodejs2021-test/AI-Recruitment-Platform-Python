"""Helpers that keep blocking Supabase, SMTP and file work off the event loop."""
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Callable, Coroutine, List

logger = logging.getLogger("concurrency")

PAGE_SIZE = 1000

_background_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="background")
_background_tasks: set = set()


async def run_query(query: Any) -> Any:
    """Execute a Supabase query in a worker thread.

    `maybe_single()` returns None when no row matches; that is normalised to a response
    whose `data` is None so callers can handle "not found" the same way everywhere.
    """
    result = await asyncio.to_thread(query.execute)
    return result if result is not None else SimpleNamespace(data=None, count=None)


async def fetch_all(build_query: Callable[[], Any]) -> List[dict]:
    """Read every row of a query, page by page (PostgREST caps the size of one response)."""
    rows: List[dict] = []
    while True:
        page = (await run_query(build_query().range(len(rows), len(rows) + PAGE_SIZE - 1))).data or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows


def run_in_background(func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Run a blocking side effect (audit row, email) without delaying the response."""
    def _run() -> None:
        try:
            func(*args, **kwargs)
        except Exception:
            logger.exception("Background call %s failed", getattr(func, "__qualname__", func))

    _background_executor.submit(_run)


def spawn(coroutine: Coroutine) -> asyncio.Task:
    """Start a background task and keep a reference so it is not garbage collected mid-run."""
    task = asyncio.create_task(coroutine)
    _background_tasks.add(task)

    def _finished(done: asyncio.Task) -> None:
        _background_tasks.discard(done)
        if not done.cancelled() and done.exception():
            logger.error("Background task failed", exc_info=done.exception())

    task.add_done_callback(_finished)
    return task


def shutdown_background_workers() -> None:
    _background_executor.shutdown(wait=True)
