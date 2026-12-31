"""Minimal stateless periodic dispatcher (``ygg schedule run``).

The scheduler is deliberately tiny: it keeps NO database table and NO in-memory
state of its own. On every tick it scans ``sites_dir`` for valid plugins, reads
each manifest's ``schedules`` (only ``enabled=True`` rules), and derives an
idempotent dispatch key from the current time bucket::

    bucket = int(now.timestamp()) // schedule.interval_seconds
    key    = f"sched:{site_id}:{action}:{worker}:{interval}:{params_hash}:{bucket}"

Because :meth:`TaskStore.enqueue` deduplicates on ``idempotency_key`` (with
``dedupe_succeeded=True``), the same time bucket can never dispatch twice — even
if the scheduler restarts ten times inside one period — while crossing into the
next bucket automatically enqueues a fresh round. No daemon, no GUI, no locks.

All time-dependent behaviour accepts an injectable ``clock`` and ``sleeper`` so
tests run fully offline and deterministically (zero real ``time.sleep()``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_manifest
from yggdrasil.storage.task_store import TaskStore

Clock = Callable[[], datetime]
Sleeper = Callable[[float], None]

logger = logging.getLogger(__name__)


def _default_clock() -> datetime:
    return datetime.now(UTC)


def _default_sleeper(seconds: float) -> None:
    import time

    time.sleep(seconds)


def _params_hash(params: dict[str, Any] | None) -> str:
    """Stable short hash of normalized schedule params."""
    canonical = json.dumps(
        params or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _idempotency_key(
    site_id: str,
    action: str,
    bucket: int,
    *,
    worker: str = "",
    interval_seconds: int = 0,
    params: dict[str, Any] | None = None,
) -> str:
    """Idempotency key covering site/action/worker/interval/params/time bucket (M11).

    Including ``worker``, ``interval_seconds`` and the normalized ``params``
    hash prevents two schedules with the same action but different params or
    workers from silently colliding, and prevents re-dispatch when an
    ``interval_seconds`` change shifts bucket boundaries.
    """
    return (
        f"sched:{site_id}:{action}:{worker}:{interval_seconds}:"
        f"{_params_hash(params)}:{bucket}"
    )


def _build_task(
    site_id: str,
    schedule: Any,
    bucket: int,
    now: datetime,
) -> Task:
    return Task(
        task_id=uuid.uuid4().hex,
        site_id=site_id,
        worker_type=schedule.worker,  # type: ignore[arg-type]
        action=schedule.action,
        target_url=schedule.target_url,
        params=dict(schedule.params),
        idempotency_key=_idempotency_key(
            site_id,
            schedule.action,
            bucket,
            worker=schedule.worker,
            interval_seconds=schedule.interval_seconds,
            params=schedule.params,
        ),
        priority=schedule.priority,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )


def discover_schedules(sites_dir: str | Path) -> list[tuple[str, Any]]:
    """Return ``(site_id, schedule)`` pairs for every enabled schedule.

    Invalid manifests are skipped (never fatal) but logged with structured
    context (site id + exception detail) instead of silently swallowed (L3).
    """
    base = Path(sites_dir)
    out: list[tuple[str, Any]] = []
    if not base.is_dir():
        return out
    for entry in sorted(base.iterdir()):
        if not entry.is_dir() or entry.name.startswith("_"):
            continue
        if not (entry / "manifest.yaml").is_file():
            continue
        try:
            manifest = load_manifest(base, entry.name)
        except Exception as exc:  # noqa: BLE001 - invalid sites are skipped, not fatal
            logger.warning(
                "scheduler: skipping site %s due to invalid manifest: %s: %s",
                entry.name,
                type(exc).__name__,
                exc,
                exc_info=True,
                extra={
                    "site_id": entry.name,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            continue
        for schedule in manifest.schedules:
            if schedule.enabled:
                out.append((manifest.site_id, schedule))
    return out


def tick(
    task_store: TaskStore,
    sites_dir: str | Path,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Dispatch one scheduling round; return the ids of newly enqueued tasks.

    Tasks that deduplicate against an already-active/succeeded key are simply
    absent from the returned list (they were not inserted).
    """
    ts = now if now is not None else _default_clock()
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    enqueued: list[str] = []
    for site_id, schedule in discover_schedules(sites_dir):
        bucket = int(ts.timestamp()) // schedule.interval_seconds
        task = _build_task(site_id, schedule, bucket, ts)
        _, inserted = task_store.enqueue(task, dedupe_succeeded=True, now=ts)
        if inserted:
            enqueued.append(task.task_id)
    return enqueued


def run_loop(
    task_store: TaskStore,
    sites_dir: str | Path,
    *,
    max_ticks: int | None = None,
    poll_interval: float = 5.0,
    clock: Clock | None = None,
    sleeper: Sleeper | None = None,
) -> list[str]:
    """Run :func:`tick` repeatedly until ``max_ticks`` (or forever if None).

    ``clock`` and ``sleeper`` are injectable so tests drive time deterministically
    without any real sleeping.
    """
    clock_fn = clock or _default_clock
    sleep_fn = sleeper or _default_sleeper
    all_enqueued: list[str] = []
    ticks_done = 0
    while max_ticks is None or ticks_done < max_ticks:
        all_enqueued.extend(tick(task_store, sites_dir, now=clock_fn()))
        ticks_done += 1
        if max_ticks is not None and ticks_done >= max_ticks:
            break
        sleep_fn(poll_interval)
    return all_enqueued
