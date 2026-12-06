"""File work must settle before its owner removes the working directory."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any


async def finish_past_cancel[T](task: asyncio.Future[T]) -> T:
    """Wait for a shielded `task` to truly finish after its waiter was cancelled.

    Cancellation signals still aimed at the caller are swallowed -- the task keeps running through
    its finally blocks -- and its own outcome then surfaces from the result.
    """
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    return task.result()


#: Worker-thread calls not yet finished; a virtual test clock waits for them before it jumps time.
in_flight = 0


async def owned_io[T](function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    global in_flight
    in_flight += 1
    work = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    work.add_done_callback(_finished)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # The work's own outcome is retrieved, not reported; the caller sees only the cancellation.
        with contextlib.suppress(BaseException):
            await finish_past_cancel(work)
        raise


def _finished(_: asyncio.Future[Any]) -> None:
    global in_flight
    in_flight -= 1
