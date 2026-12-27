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
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from yggdrasil.capabilities.retry import NonRetryableError
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.errors import CapabilityNotDeclaredError, ContractViolationError
from yggdrasil.contracts.event import Event
from yggdrasil.contracts.plugin import PluginResult, TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.storage.artifact_store import ArtifactStore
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


def _artifact_target(artifact_store: ArtifactStore, storage_uri: str) -> Path | None:
    """Resolve ``storage_uri`` safely inside ``artifact_store.root`` (or None)."""
    if not storage_uri:
        return None
    rel = PurePosixPath(storage_uri)
    if rel.is_absolute() or ".." in rel.parts:
        return None
    candidate = artifact_store.root.joinpath(*rel.parts)
    try:
        candidate.resolve().relative_to(artifact_store.root.resolve())
    except ValueError:
        return None
    return candidate


def persist_plugin_artifacts(
    artifacts: list[Artifact],
    *,
    artifact_store: ArtifactStore,
    task: Task,
    event_store: EventStore,
    now: datetime | None = None,
) -> list[Artifact]:
    """Ensure plugin-returned artifacts are stored on disk and emit audit events.

    ``ctx.artifact_writer(...)`` writes bytes immediately and returns an
    ``Artifact``; those files already exist and are verified here. An ``Artifact``
    not yet on disk is written through ``artifact_store.save`` when raw bytes
    are attached (``raw_bytes`` attribute); otherwise a warning ``custom`` event
    records the missing payload instead of failing silently. Returns the list
    of artifacts actually present on disk (deduplicated by ``artifact_id``).
    """
    ts = utc_now(now)
    persisted: list[Artifact] = []
    seen: set[str] = set()
    for art in artifacts:
        if art.artifact_id in seen:
            continue
        target = _artifact_target(artifact_store, art.storage_uri)
        on_disk = target is not None and target.is_file()
        current = art
        if not on_disk:
            raw = getattr(art, "raw_bytes", None)
            if not isinstance(raw, (bytes, bytearray)):
                raw = getattr(art, "_raw_bytes", None)
            if isinstance(raw, (bytes, bytearray)):
                current = artifact_store.save(
                    artifact_id=art.artifact_id,
                    site_id=art.site_id or task.site_id,
                    task_id=art.task_id or task.task_id,
                    data=bytes(raw),
                    content_type=art.content_type,
                    source_url=art.source_url,
                    http_status=art.http_status,
                    etag=art.etag,
                    fetched_at=art.fetched_at,
                )
            else:
                seen.add(art.artifact_id)
                event_store.append(
                    Event(
                        event_id=new_id(),
                        event_type="custom",
                        severity="warning",
                        site_id=task.site_id,
                        task_id=task.task_id,
                        message=(
                            f"artifact {art.artifact_id!r} returned without raw bytes "
                            "and missing from ArtifactStore"
                        ),
                        metadata={"artifact_id": art.artifact_id, "storage_uri": art.storage_uri},
                        created_at=ts,
                    )
                )
                continue
        seen.add(art.artifact_id)
        persisted.append(current)
        event_store.append(
            Event(
                event_id=new_id(),
                event_type="artifact_saved",
                severity="info",
                site_id=task.site_id,
                task_id=task.task_id,
                message=f"artifact saved: {current.storage_uri}",
                metadata={
                    "artifact_id": current.artifact_id,
                    "storage_uri": current.storage_uri,
                    "content_hash": current.content_hash,
                    "byte_size": current.byte_size,
                },
                created_at=ts,
            )
        )
    return persisted


def persist_plugin_result(
    result: PluginResult,
    *,
    task: Task,
    task_store: TaskStore,
    record_store: RecordStore,
    event_store: EventStore,
    record_writer: Callable[[Record], None] | None = None,
    artifact_store: ArtifactStore | None = None,
    now: datetime | None = None,
) -> None:
    """Persist every structured part of a :class:`PluginResult`.

    Records are written through ``record_writer`` (defaulting to
    ``record_store.save``) so the watch worker can inject diff-aware saving.
    ``next_tasks`` are converted into full :class:`Task` objects with
    ``parent_task_id`` set to the producing task and enqueued with
    ``dedupe_succeeded=True`` (natural graph-traversal dedup + loop prevention).
    ``events`` are appended to the audit ledger. When ``artifact_store`` is
    supplied, non-empty ``result.artifacts`` are also persisted via
    :func:`persist_plugin_artifacts`.
    """
    ts = utc_now(now)
    if artifact_store is not None and result.artifacts:
        persist_plugin_artifacts(
            result.artifacts,
            artifact_store=artifact_store,
            task=task,
            event_store=event_store,
            now=ts,
        )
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


def mark_artifacts_diagnostic(
    artifact_store: ArtifactStore | None,
    storage_uris: Iterable[str] | None,
) -> int:
    """Mark the given snapshot URIs as ``diagnostic`` for failure forensics.

    No-op when ``artifact_store`` is missing or does not support retention
    classes, so standalone/exported contracts are never broken.
    """
    if artifact_store is None or not storage_uris:
        return 0
    setter = getattr(artifact_store, "set_retention_class", None)
    if not callable(setter):
        return 0
    marked = 0
    for uri in dict.fromkeys(storage_uris):
        if setter(uri, "diagnostic"):
            marked += 1
    return marked


def mark_failed_safe(
    task_store: TaskStore,
    task: Task,
    lease_owner: str,
    exc: BaseException,
    now: datetime | None = None,
    *,
    artifact_store: ArtifactStore | None = None,
    storage_uris: Iterable[str] | None = None,
) -> None:
    """Classify ``exc`` and record failure via :meth:`TaskStore.mark_failed`.

    When ``artifact_store`` and ``storage_uris`` are supplied, snapshots already
    saved by the failed attempt are marked ``diagnostic`` so GC keeps them
    longer for debugging. Omitting them preserves legacy behavior exactly.
    """
    message = f"{type(exc).__name__}: {exc}"
    task_store.mark_failed(
        task.task_id, lease_owner, message, retryable=classify_error(exc), now=now
    )
    if artifact_store is not None and storage_uris:
        mark_artifacts_diagnostic(artifact_store, storage_uris)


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

