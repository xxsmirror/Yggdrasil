"""Shared deterministic helpers for storage tests."""
from __future__ import annotations

from datetime import UTC, datetime

from yggdrasil.contracts.task import Task

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def make_task(
    task_id: str,
    *,
    worker_type: str = "graph",
    site_id: str = "demo",
    action: str = "poll",
    idempotency_key: str | None = None,
    priority: int = 50,
    max_attempts: int = 3,
    next_run_at: datetime | None = None,
    created_at: datetime | None = None,
) -> Task:
    """Build a fully-formed pending Task with deterministic timestamps."""
    return Task(
        task_id=task_id,
        site_id=site_id,
        worker_type=worker_type,  # type: ignore[arg-type]
        action=action,
        idempotency_key=task_id if idempotency_key is None else idempotency_key,
        priority=priority,
        status="pending",
        attempt=0,
        max_attempts=max_attempts,
        next_run_at=next_run_at if next_run_at is not None else T0,
        created_at=created_at if created_at is not None else T0,
        updated_at=T0,
    )
