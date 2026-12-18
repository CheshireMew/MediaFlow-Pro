from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal

ServiceWorkload = Literal[
    "control",
    "snapshot",
    "project",
    "wait",
    "runtime",
    "preview",
    "tool",
    "lifecycle",
]


class ServiceBusyError(RuntimeError):
    pass


class ServiceStoppingError(ServiceBusyError):
    pass


@dataclass(frozen=True, slots=True)
class _PoolConfiguration:
    workers: int
    max_waiters: int
    admission_timeout: float


_POOL_CONFIGURATIONS: dict[ServiceWorkload, _PoolConfiguration] = {
    "control": _PoolConfiguration(workers=2, max_waiters=16, admission_timeout=0.5),
    "snapshot": _PoolConfiguration(workers=2, max_waiters=16, admission_timeout=0.5),
    "project": _PoolConfiguration(workers=8, max_waiters=64, admission_timeout=2.0),
    "wait": _PoolConfiguration(workers=8, max_waiters=64, admission_timeout=0.5),
    "runtime": _PoolConfiguration(workers=4, max_waiters=32, admission_timeout=3.0),
    "preview": _PoolConfiguration(workers=4, max_waiters=32, admission_timeout=10.0),
    "tool": _PoolConfiguration(workers=2, max_waiters=16, admission_timeout=10.0),
    "lifecycle": _PoolConfiguration(workers=2, max_waiters=8, admission_timeout=2.0),
}


class _BoundedExecutionPool:
    def __init__(self, name: str, configuration: _PoolConfiguration) -> None:
        self._name = name
        self._configuration = configuration
        self._executor = ThreadPoolExecutor(
            max_workers=configuration.workers,
            thread_name_prefix=f"mediaflow-service-{name}",
        )
        self._slots = asyncio.Semaphore(configuration.workers)
        self._state_lock = threading.Lock()
        self._waiters = 0
        self._futures: set[Future[Any]] = set()
        self._closed = False

    @property
    def pending_count(self) -> int:
        with self._state_lock:
            return self._waiters + len(self._futures)

    async def run(self, operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        with self._state_lock:
            if self._closed:
                raise RuntimeError(f"Editor Service {self._name} executor is closed")
            if self._waiters >= self._configuration.max_waiters:
                raise ServiceBusyError(
                    f"Editor Service {self._name} workload has reached its admission limit"
                )
            self._waiters += 1
        try:
            try:
                await asyncio.wait_for(
                    self._slots.acquire(),
                    timeout=self._configuration.admission_timeout,
                )
            except TimeoutError as error:
                raise ServiceBusyError(
                    f"Editor Service {self._name} workload is busy; retry the request"
                ) from error
        finally:
            with self._state_lock:
                self._waiters -= 1

        loop = asyncio.get_running_loop()
        try:
            future = self._executor.submit(partial(operation, *args, **kwargs))
        except BaseException:
            self._slots.release()
            raise
        with self._state_lock:
            self._futures.add(future)

        def finished(completed: Future[Any]) -> None:
            with self._state_lock:
                self._futures.discard(completed)
            loop.call_soon_threadsafe(self._slots.release)

        future.add_done_callback(finished)
        pending = asyncio.wrap_future(future, loop=loop)
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            # Cancellation of the caller cannot free admission while the
            # submitted thread still owns work or waits to start.
            pending.add_done_callback(
                lambda completed: None if completed.cancelled() else completed.exception()
            )
            raise

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)


class ServiceExecutionPools:
    """Bounded, workload-specific ownership for every blocking service call."""

    def __init__(self) -> None:
        self._pools = {
            name: _BoundedExecutionPool(name, configuration)
            for name, configuration in _POOL_CONFIGURATIONS.items()
        }

    async def run(
        self,
        workload: ServiceWorkload,
        operation: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        return await self._pools[workload].run(operation, *args, **kwargs)

    def close(self) -> None:
        for pool in self._pools.values():
            pool.close()

    @property
    def pending_count(self) -> int:
        return sum(pool.pending_count for pool in self._pools.values())
