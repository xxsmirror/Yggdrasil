"""Shared pure helpers for runtime workers.

This module deliberately contains **no worker classes** and **no cross-worker
imports**. It only extracts the small, reusable pieces that both the graph and
watch workers need, so the two workers never import each other (per
``docs/rules/10-architecture.md`` worker-isolation rule). Keeping these as free
functions (rather than a shared ``BaseCrawler`` god-class) follows
``docs/rules/20-coding-standards.md``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from yggdrasil.capabilities.retry import NonRetryableError
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.errors import CapabilityNotDeclaredError, ContractViolationError
from yggdrasil.contracts.event import Event
from yggdrasil.contracts.plugin import PluginResult, TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore


def new_id(prefix: str = "") -> str:
    """Generate a unique id (uuid4 hex, optional prefix)."""
    return f"{prefix}{uuid.uuid4().hex}" if prefix else uuid.uuid4().hex


def utc_now(now: datetime | None = None) -> datetime:
    """Normalize an optional datetime to aware UTC (defaults to current UTC)."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def execute_plugin(
    mode: str,
    *,
    task: Task,
    ctx: GatedCapabilityContext,
    parser: Any,
    connector: Any,
    artifact: Artifact | None = None,
    raw_bytes: bytes | None = None,
) -> PluginResult:
    """Dispatch plugin execution by site ``mode`` (``lite`` / ``full``).

    * ``lite``: the worker has already fetched + saved the artifact; the parser
      is invoked as ``parser.parse(artifact, raw_bytes)``.
    * ``full``: the connector is invoked as ``connector.run(task, ctx)`` and is
      responsible for its own acquisition.
    """
    if mode == "lite":
        if parser is None:
            raise ContractViolationError("lite mode requires a parser module")
        if artifact is None or raw_bytes is None:
            raise ContractViolationError("lite mode requires a fetched artifact and raw bytes")
        return parser.parse(artifact, raw_bytes)
    if mode == "full":
        if connector is None:
            raise ContractViolationError("full mode requires a connector module")
        return connector.run(task, ctx)
    raise ContractViolationError(f"unsupported site mode: {mode!r}")


def persist_plugin_result(
    result: PluginResult,
    *,
    task: Task,
    task_store: TaskStore,
    record_store: RecordStore,
    event_store: EventStore,
    record_writer: Callable[[Record], None] | None = None,
    now: datetime | None = None,
) -> None:
    """Persist every structured part of a :class:`PluginResult`.

    Records are written through ``record_writer`` (defaulting to
    ``record_store.save``) so the watch worker can inject diff-aware saving.
    ``next_tasks`` are converted into full :class:`Task` objects with
    ``parent_task_id`` set to the producing task and enqueued with
    ``dedupe_succeeded=True`` (natural graph-traversal dedup + loop prevention).
    ``events`` are appended to the audit ledger. Artifacts are persisted by the
    worker itself (it holds the raw bytes); this helper handles the structured
    outputs.
    """
    ts = utc_now(now)
    writer = record_writer or record_store.save
    for record in result.records:
        writer(record)
    for spec in result.next_tasks:
        _enqueue_spec(spec, parent_task=task, task_store=task_store, now=ts)
    for spec in result.events:
        event_store.append(_build_event(spec, task=task, now=ts))


def classify_error(exc: BaseException) -> bool:
    """Return ``True`` when an exception is worth retrying.

    Non-retryable: HTTP 404 (:class:`NonRetryableError`), undeclared-capability
    access, and contract violations (programming errors that retrying will not
    fix). Everything else (network blips, 429/5xx, transient plugin errors) is
    treated as retryable.
    """
    return not isinstance(
        exc, (NonRetryableError, CapabilityNotDeclaredError, ContractViolationError)
    )


def mark_failed_safe(
    task_store: TaskStore,
    task: Task,
    lease_owner: str,
    exc: BaseException,
    now: datetime | None = None,
) -> None:
    """Classify ``exc`` and record the failure via :meth:`TaskStore.mark_failed`."""
    message = f"{type(exc).__name__}: {exc}"
    task_store.mark_failed(
        task.task_id, lease_owner, message, retryable=classify_error(exc), now=now
    )


def _enqueue_spec(
    spec: TaskSpec,
    *,
    parent_task: Task,
    task_store: TaskStore,
    now: datetime,
) -> None:
    """Convert a lightweight :class:`TaskSpec` into a full :class:`Task` and enqueue it.

    ``parent_task_id`` is always set to the producing task's id so traversal
    lineage is preserved; ``dedupe_succeeded=True`` prevents re-crawling pages that
    already succeeded (loop prevention).
    """
    full = Task(
        task_id=new_id(),
        site_id=spec.site_id,
        worker_type=spec.worker_type,  # type: ignore[arg-type]
        action=spec.action,
        target_url=spec.target_url,
        params=dict(spec.params),
        idempotency_key=spec.idempotency_key,
        priority=spec.priority,
        status="pending",
        attempt=0,
        max_attempts=3,
        next_run_at=now,
        parent_task_id=parent_task.task_id,
        created_at=now,
        updated_at=now,
    )
    task_store.enqueue(full, dedupe_succeeded=True, now=now)


def _build_event(spec: Any, *, task: Task, now: datetime) -> Event:
    """Build a full :class:`Event` from a lightweight :class:`EventSpec`."""
    return Event(
        event_id=new_id(),
        event_type=spec.event_type,  # type: ignore[arg-type]
        severity=spec.severity,  # type: ignore[arg-type]
        site_id=task.site_id,
        task_id=task.task_id,
        message=spec.message,
        metadata=dict(spec.metadata),
        created_at=now,
    )

