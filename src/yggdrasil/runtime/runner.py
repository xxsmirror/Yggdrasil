"""Thread-pool worker execution for ``ygg run --concurrency N``.

Design constraints:
* ``concurrency == 1`` takes the lightweight single-thread path, preserving the
  exact behaviour of the original CLI ``run`` command.
* ``concurrency > 1`` uses :class:`concurrent.futures.ThreadPoolExecutor`. Every
  thread instantiates **its own** ``TaskStore`` / ``RecordStore`` / ``EventStore``
  SQLite connections (never shared across threads) and uses a unique
  ``lease_owner`` containing the thread index (e.g. ``watch-pid1234-t0``).
* All threads share one :class:`SiteLimiterRegistry`, one thread-safe remaining
  quota counter (when ``max_tasks`` is set), and one ``stop_event`` for graceful
  shutdown on ``KeyboardInterrupt``.
* Worker implementations stay untouched: the shared registry is installed in
  context-local state for each thread, so ``plugin_loader`` binds the same
  per-site ``RateLimiter`` and ``CircuitBreaker`` for every thread.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from yggdrasil.contracts.config import default_lease_ttl_seconds
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import (
    SiteLimiterRegistry,
    reset_active_site_limiter_registry,
    set_active_site_limiter_registry,
)
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.runtime.workers.media import MediaWorker
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

VALID_WORKERS = frozenset({"watch", "graph", "media"})
DEFAULT_SINGLE_THREAD_MAX_TASKS = 1000
# Serializes first-time SQLite schema/WAL initialization when several threads
# open the same database files concurrently on Windows.
_STORE_INIT_LOCK = threading.Lock()


@dataclass(frozen=True)
class PoolStats:
    """Aggregated outcome of a worker pool run."""

    processed: int = 0
    succeeded: int = 0
    failed: int = 0

    def __add__(self, other: PoolStats) -> PoolStats:
        """Combine stats from two worker threads."""
        return PoolStats(
            processed=self.processed + other.processed,
            succeeded=self.succeeded + other.succeeded,
            failed=self.failed + other.failed,
        )


class _TaskQuota:
    """Thread-safe remaining-task budget shared by all worker threads."""

    def __init__(self, limit: int) -> None:
        self._lock = threading.Lock()
        self._remaining = limit

    def try_reserve(self) -> bool:
        """Atomically reserve one task slot; ``False`` once exhausted."""
        with self._lock:
            if self._remaining <= 0:
                return False
            self._remaining -= 1
            return True

    def release(self) -> None:
        """Return an unused reservation (claimed no task)."""
        with self._lock:
            self._remaining += 1

    @property
    def remaining(self) -> int:
        """Current number of unreserved task slots."""
        with self._lock:
            return self._remaining


def _build_stores(data_dir: Path) -> tuple[TaskStore, ArtifactStore, RecordStore, EventStore]:
    """Create a fresh set of stores with private SQLite connections."""
    with _STORE_INIT_LOCK:
        return (
            TaskStore(data_dir / "tasks.db"),
            ArtifactStore(data_dir / "artifacts"),
            RecordStore(data_dir / "records.db"),
            EventStore(data_dir / "events.db"),
        )


def _close_stores(stores: tuple[TaskStore, ArtifactStore, RecordStore, EventStore]) -> None:
    """Close all SQLite connections owned by this thread."""
    stores[0].close()
    stores[2].close()
    stores[3].close()


def _build_worker(
    worker_type: str,
    stores: tuple[TaskStore, ArtifactStore, RecordStore, EventStore],
    *,
    sites_dir: Path,
    lease_owner: str | None,
    lease_ttl_seconds: int,
    clock: Any | None,
    sleeper: Any | None,
    http_client: Any | None,
    site_id: str | None = None,
) -> Any:
    """Instantiate the requested worker with thread-local stores."""
    kwargs: dict[str, Any] = {
        "task_store": stores[0],
        "artifact_store": stores[1],
        "record_store": stores[2],
        "event_store": stores[3],
        "lease_ttl_seconds": lease_ttl_seconds,
        "clock": clock,
        "sleeper": sleeper,
    }
    if lease_owner is not None:
        kwargs["lease_owner"] = lease_owner
    if site_id is not None:
        kwargs["site_id"] = site_id
    if worker_type == "graph":
        return GraphWorker(sites_dir=sites_dir, http_client=http_client, **kwargs)
    if worker_type == "watch":
        return WatchWorker(sites_dir=sites_dir, http_client=http_client, **kwargs)
    if worker_type == "media":
        return MediaWorker(sites_dir=sites_dir, http_client=http_client, **kwargs)
    raise ValueError(f"unsupported worker_type: {worker_type!r}")


def _outcome_stats(task_store: TaskStore, task: Task) -> PoolStats:
    """Read the final ledger status of a processed task to classify its outcome."""
    stored = task_store.get_task(task.task_id)
    if stored is not None and stored.status == "succeeded":
        return PoolStats(processed=1, succeeded=1)
    return PoolStats(processed=1, failed=1)


def _stats_from_tasks(
    task_store: TaskStore, tasks: list[Task]
) -> PoolStats:
    """Aggregate stats for the single-thread path."""
    stats = PoolStats()
    for task in tasks:
        stats += _outcome_stats(task_store, task)
    return stats


def run_worker_pool(
    worker_type: str,
    data_dir: str | Path,
    sites_dir: str | Path,
    *,
    concurrency: int = 1,
    max_tasks: int | None = None,
    once: bool = False,
    clock: Any | None = None,
    sleeper: Any | None = None,
    http_client: Any | None = None,
    http_client_factory: Callable[[int], Any] | None = None,
    limiter_registry: SiteLimiterRegistry | None = None,
    stop_event: threading.Event | None = None,
    lease_ttl_seconds: int | None = None,
    now: datetime | None = None,
    site_id: str | None = None,
) -> PoolStats:
    """Run ``worker_type`` tasks with ``concurrency`` worker threads.

    ``concurrency=1`` uses the original single-thread execution path. For
    ``concurrency>1`` each thread owns private stores and a unique
    ``lease_owner``, while sharing ``limiter_registry`` (created if omitted),
    the ``max_tasks`` budget and ``stop_event``. On ``KeyboardInterrupt`` the
    pool stops claiming new tasks and waits for in-flight tasks to finish.
    """
    if worker_type not in VALID_WORKERS:
        raise ValueError(f"unsupported worker_type: {worker_type!r}")
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    if max_tasks is not None and max_tasks < 0:
        raise ValueError("max_tasks must be >= 0")

    data_path = Path(data_dir)
    sites_path = Path(sites_dir)
    data_path.mkdir(parents=True, exist_ok=True)
    if lease_ttl_seconds is None:
        lease_ttl_seconds = default_lease_ttl_seconds()

    if concurrency == 1:
        stores = _build_stores(data_path)
        try:
            client = http_client_factory(0) if http_client_factory is not None else http_client
            worker = _build_worker(
                worker_type,
                stores,
                sites_dir=sites_path,
                lease_owner=None,
                lease_ttl_seconds=lease_ttl_seconds,
                clock=clock,
                sleeper=sleeper,
                http_client=client,
                site_id=site_id,
            )
            if once:
                task = worker.run_once(now=now)
                processed = [task] if task is not None else []
            else:
                processed = worker.run_until_empty(
                    max_tasks=(
                        max_tasks if max_tasks is not None else DEFAULT_SINGLE_THREAD_MAX_TASKS
                    ),
                    now=now,
                )
            return _stats_from_tasks(stores[0], processed)
        finally:
            _close_stores(stores)

    # Initialize schema + WAL once before threads open private connections.
    _close_stores(_build_stores(data_path))

    registry = limiter_registry or SiteLimiterRegistry(clock=clock, sleeper=sleeper)
    event = stop_event or threading.Event()
    effective_max = 1 if once else max_tasks
    quota = _TaskQuota(effective_max) if effective_max is not None else None

    def _thread_loop(index: int) -> PoolStats:
        stores = _build_stores(data_path)
        owner = f"{worker_type}-pid{os.getpid()}-t{index}"
        client = http_client_factory(index) if http_client_factory is not None else http_client
        worker = _build_worker(
            worker_type,
            stores,
            sites_dir=sites_path,
            lease_owner=owner,
            lease_ttl_seconds=lease_ttl_seconds,
            clock=clock,
            sleeper=sleeper,
            http_client=client,
            site_id=site_id,
        )
        token = set_active_site_limiter_registry(registry)
        stats = PoolStats()
        try:
            while not event.is_set():
                if quota is not None and not quota.try_reserve():
                    break
                task: Task | None = None
                try:
                    task = worker.run_once(now=now)
                finally:
                    if task is None and quota is not None:
                        quota.release()
                if task is None:
                    break
                stats += _outcome_stats(stores[0], task)
        finally:
            reset_active_site_limiter_registry(token)
            _close_stores(stores)
        return stats

    total = PoolStats()
    with ThreadPoolExecutor(
        max_workers=concurrency, thread_name_prefix=f"ygg-{worker_type}"
    ) as pool:
        futures = [pool.submit(_thread_loop, index) for index in range(concurrency)]
        try:
            for future in as_completed(futures):
                total += future.result()
        except KeyboardInterrupt:
            event.set()
            for future in as_completed(futures):
                total += future.result()
    return total
