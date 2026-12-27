"""Retry policy shared by the legacy and edge tunnel loops."""
import asyncio
import random

STABLE_OPEN_S = 5.0


def retry_delay(attempt: int, *, first: float, cap: float) -> float:
    """Full jitter; attempt zero is the first retry after a stable stream."""
    return random.uniform(0, min(cap, first * 2 ** min(attempt, 6)))


async def wait_to_retry(stopped: asyncio.Event, delay: float) -> None:
    """Let stop interrupt the backoff without starting another connection."""
    if delay <= 0:
        await asyncio.sleep(0)
        return
    try:
        await asyncio.wait_for(stopped.wait(), timeout=delay)
    except TimeoutError:
        pass
