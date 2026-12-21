"""Bound dashboard work independently of inference's worker capacity."""
import functools
import inspect
import asyncio

import anyio
from anyio.lowlevel import RunVar
from fastapi import HTTPException
from fastapi.routing import APIRoute


# Two running queries plus a small, bounded async queue for dashboard bursts.
_MAX_WAITING = 16
_QUEUE_WAIT = 5.0


async def run_observation(fn, *args, **kwargs):
    # One limiter per event loop, without retaining stopped loops. AnyIO's
    # RunVar is scoped to the running backend, including test/app restarts.
    try:
        limiter = _limiter.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(2)
        _limiter.set(limiter)
    try:
        workers = _workers.get()
    except LookupError:
        workers = anyio.CapacityLimiter(2)
        _workers.set(workers)
    try:
        admission = _admission.get()
    except LookupError:
        admission = anyio.CapacityLimiter(2 + _MAX_WAITING)
        _admission.set(admission)
    try:
        admission.acquire_nowait()
    except anyio.WouldBlock:
        raise HTTPException(503, "统计查询繁忙，请稍后重试",
                            headers={"Retry-After": "2"}) from None
    acquired = False
    try:
        try:
            # Wait without taking a thread or a DB connection. A page loads
            # several endpoints together; that is a burst, not overload.
            with anyio.fail_after(_QUEUE_WAIT):
                await limiter.acquire()
            acquired = True
        except TimeoutError:
            raise HTTPException(503, "统计查询繁忙，请稍后重试",
                                headers={"Retry-After": "2"}) from None
        # Use a separate limiter so observation never occupies the default
        # AnyIO tokens used by authentication and sync gateway operations.
        task = asyncio.create_task(anyio.to_thread.run_sync(
            functools.partial(fn, *args, **kwargs), limiter=workers))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # SQL cannot be interrupted by cancelling its awaiter. Keep the
            # permit and dependency Session alive until its bounded I/O ends.
            with anyio.CancelScope(shield=True):
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not task.cancelled():
                    task.exception()
            raise
    finally:
        if acquired:
            limiter.release()
        admission.release()


_limiter = RunVar("wb_observation_admission")
_workers = RunVar("wb_observation_workers")
_admission = RunVar("wb_observation_queue")


class ObservationRoute(APIRoute):
    def __init__(self, path, endpoint, **kwargs):
        if not inspect.iscoroutinefunction(endpoint):
            original = endpoint

            @functools.wraps(original)
            async def endpoint(*args, **kw):
                return await run_observation(original, *args, **kw)

            # Resolve forward annotations in the original module, not here.
            endpoint.__signature__ = inspect.signature(original, eval_str=True)
        super().__init__(path, endpoint, **kwargs)
