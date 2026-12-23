"""Several requests to Immich at once: most of the time of a large job is waiting for answers."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any, Callable, Iterable, TypeVar

# Photos written at the same time. A few are enough to make up for the waiting; more would only slow
# Immich down for everybody using it.
WRITERS = 4
READERS = 8

T = TypeVar("T")
R = TypeVar("R")


def read_all(items: Iterable[T], read: Callable[[T], R]) -> list[R]:
    """`read` for each item, several at once; the results in the order of the items."""
    with ThreadPoolExecutor(READERS) as pool:
        return list(pool.map(read, items))


def write_all(items: Iterable[T], write: Callable[[T], Any], progress: Callable[[int, int], None], *,
              failed: Callable[[T, Exception], None] | None = None) -> None:
    """`write` for each item, several at once.

    `failed` and `progress` are called in the calling thread; `failed` may accept an error by returning.
    After any other error, or when `progress` raises because the job was cancelled, no new writes are
    started. Those already on their way are waited for before the error is raised, so the caller can
    log everything that was written (each `write` has to note what it did).
    """
    todo = list(items)
    progress(0, len(todo))
    rest = iter(todo)
    running: dict[Future[Any], T] = {}
    done = 0
    stop: Exception | None = None
    with ThreadPoolExecutor(WRITERS) as pool:
        while True:
            while stop is None and len(running) < WRITERS:
                try:
                    item = next(rest)
                except StopIteration:
                    break
                running[pool.submit(write, item)] = item
            if not running:
                break
            for future in wait(running, return_when=FIRST_COMPLETED).done:
                item = running.pop(future)
                done += 1
                try:
                    try:
                        future.result()
                    except Exception as exc:
                        if failed is None:
                            raise
                        failed(item, exc)
                    progress(done, len(todo))
                except Exception as exc:
                    stop = stop or exc
    if stop is not None:
        raise stop
