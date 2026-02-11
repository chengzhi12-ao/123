from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable, Iterable, Optional, TypeVar
from apscheduler.schedulers.asyncio import AsyncIOScheduler


class ServiceStatus(str, Enum):
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    UNHEALTHY = "UNHEALTHY"
    RECOVERING = "RECOVERING"


@dataclass
class ServiceRuntime:
    status: ServiceStatus = ServiceStatus.STARTING
    status_changed_at: float = 0.0
    consecutive_failures: int = 0

    def set_status(self, status: ServiceStatus) -> None:
        if self.status != status:
            self.status = status
            self.status_changed_at = time.time()


T = TypeVar("T")


async def run_limited(
    items: Iterable[T],
    func: Callable[[T], Awaitable[None]],
    *,
    concurrency: int = 5,
) -> None:
    sem = asyncio.Semaphore(concurrency)

    async def _wrap(item: T) -> None:
        async with sem:
            await func(item)

    await asyncio.gather(*(_wrap(i) for i in items))


class Scheduler:
    def __init__(self) -> None:
        self._scheduler = AsyncIOScheduler()
        self._stop_event = asyncio.Event()

    def add_job(self, coro_func, seconds: int) -> None:
        self._scheduler.add_job(lambda: asyncio.create_task(coro_func()), trigger="interval", seconds=seconds)

    def start(self) -> None:
        self._scheduler.start()

    def shutdown(self) -> None:
        try:
            self._scheduler.shutdown(wait=False)
        except Exception:
            pass
        self._stop_event.set()

    async def run_forever(self) -> None:
        await self._stop_event.wait()
