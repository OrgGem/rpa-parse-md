"""Simple ENV-configurable concurrency limiter with FIFO waiting queue."""

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, TypeVar

T = TypeVar("T")


class QueueFullError(Exception):
    """Raised when waiting requests exceed MAX_QUEUE_SIZE."""


class QueueTimeoutError(Exception):
    """Raised when a queued request exceeds QUEUE_WAIT_TIMEOUT_SECONDS."""


@dataclass
class LimiterStats:
    max_concurrent: int
    max_queue_size: int
    queue_wait_timeout: float
    active: int
    queued: int

    def to_dict(self) -> dict:
        return {
            "max_concurrent": self.max_concurrent,
            "max_queue_size": self.max_queue_size,
            "queue_wait_timeout_seconds": self.queue_wait_timeout,
            "active": self.active,
            "queued": self.queued,
        }


class ParseConcurrencyLimiter:
    """Limits parallel CPU-bound parse jobs using an asyncio FIFO queue + bounded thread pool."""

    def __init__(
        self,
        max_concurrent: int = 2,
        max_queue_size: int = 0,
        queue_wait_timeout: float = 0.0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        if max_queue_size < 0:
            raise ValueError("max_queue_size must be >= 0")
        if queue_wait_timeout < 0:
            raise ValueError("queue_wait_timeout must be >= 0")

        self.max_concurrent = max_concurrent
        self.max_queue_size = max_queue_size
        self.queue_wait_timeout = queue_wait_timeout

        self._active = 0
        self._queued = 0
        self._executor: ThreadPoolExecutor | None = None
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None

    @classmethod
    def from_env(cls) -> "ParseConcurrencyLimiter":
        max_concurrent = int(os.environ.get("MAX_CONCURRENT_PARSES", "2"))
        max_queue_size = int(os.environ.get("MAX_QUEUE_SIZE", "0"))
        queue_wait_timeout = float(os.environ.get("QUEUE_WAIT_TIMEOUT_SECONDS", "0"))
        return cls(
            max_concurrent=max(1, max_concurrent),
            max_queue_size=max(0, max_queue_size),
            queue_wait_timeout=max(0.0, queue_wait_timeout),
        )

    def _get_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self.max_concurrent, thread_name_prefix="parse-worker")
        return self._executor

    def _get_semaphore(self, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(self.max_concurrent)
            self._sem_loop = loop
        return self._sem

    def is_queue_full(self) -> bool:
        if self.max_queue_size <= 0:
            return False
        return self._active >= self.max_concurrent and self._queued >= self.max_queue_size

    def stats(self) -> LimiterStats:
        return LimiterStats(
            max_concurrent=self.max_concurrent,
            max_queue_size=self.max_queue_size,
            queue_wait_timeout=self.queue_wait_timeout,
            active=self._active,
            queued=self._queued,
        )

    async def run(self, fn: Callable[[], T]) -> tuple[T, float]:
        """Queue if busy, then execute fn in the bounded worker pool. Returns (result, queue_wait_ms)."""
        loop = asyncio.get_running_loop()
        sem = self._get_semaphore(loop)

        if self.max_queue_size > 0 and self._queued >= self.max_queue_size and sem.locked():
            raise QueueFullError(f"Parse queue is full (max_queue_size={self.max_queue_size})")

        t_enqueue = time.perf_counter()
        self._queued += 1
        acquired = False
        try:
            if self.queue_wait_timeout > 0:
                try:
                    await asyncio.wait_for(sem.acquire(), timeout=self.queue_wait_timeout)
                except asyncio.TimeoutError as exc:
                    raise QueueTimeoutError(
                        f"Timed out waiting in parse queue after {self.queue_wait_timeout}s"
                    ) from exc
            else:
                await sem.acquire()
            acquired = True
        finally:
            self._queued -= 1

        queue_wait_ms = round((time.perf_counter() - t_enqueue) * 1000.0, 2)
        self._active += 1
        try:
            result = await loop.run_in_executor(self._get_executor(), fn)
            return result, queue_wait_ms
        finally:
            self._active -= 1
            if acquired:
                sem.release()

    def shutdown(self) -> None:
        executor = self._executor
        self._executor = None
        if executor is not None:
            executor.shutdown(wait=False)
