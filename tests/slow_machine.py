"""A slow machine, for finding tests that look too early.

GitHub's Windows runners save files far more slowly than a developer's machine, and their
timers are coarse (about 16 ms). A test that passes here a thousand times can fail there because
it looked while a file was still being saved. Before a release, run the tests that touch chats,
threads or memory once with this plugin:

    SLOW_DISK=0.1 python -m pytest -p tests.slow_machine tests/test_threads.py tests/test_integration.py

``SLOW_DISK`` is the longest extra time, in seconds, that a piece of disk work takes (each takes
a random part of it); ``SLOW_TICK`` is the timer's step. Nothing here is loaded in a normal run.
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from typing import Any

_to_thread = asyncio.to_thread
_sleep = asyncio.sleep
DISK = float(os.environ.get("SLOW_DISK", "0.1"))
TICK = float(os.environ.get("SLOW_TICK", "0.0156"))


async def to_thread(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    def slow() -> Any:
        time.sleep(random.uniform(0, DISK))
        return fn(*args, **kwargs)

    return await _to_thread(slow)


async def sleep(delay: float, result: Any = None) -> Any:
    if delay > 0:
        delay = (int(delay / TICK) + 1) * TICK
    return await _sleep(delay, result)


asyncio.to_thread = to_thread  # type: ignore[assignment]
asyncio.sleep = sleep  # type: ignore[assignment]
