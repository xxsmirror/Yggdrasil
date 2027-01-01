"""Shared pure helpers for runtime workers.

This module deliberately contains **no worker classes** and **no cross-worker
imports**. It only extracts the small, reusable pieces that both the graph and
watch workers need, so the two workers never import each other (per
``docs/rules/10-architecture.md`` worker-isolation rule). Keeping these as free
functions (rather than a shared ``BaseCrawler`` god-class) follows
``docs/rules/20-coding-standards.md``.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from yggdrasil.capabilities.retry import CircuitOpenError, NonRetryableError
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.errors import (
    CapabilityNotDeclaredError,
    ContractViolationError,
    LeaseOwnershipError,
)
from yggdrasil.contracts.event import Event
from yggdrasil.contracts.plugin import PluginResult, TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import (
    EventStore,
    RecordStore,
    sanitize_error_message,
)
from yggdrasil.storage.task_store import TaskStore

logger = logging.getLogger(__name__)

# Upper bound on derived tasks produced by a single execution (runaway guard).
MAX_NEXT_TASKS_PER_EXECUTION = 1000

# Exceptions that indicate a programming / contract bug: retrying cannot help,
# so they are dead-lettered immediately to expose the root cause.
NON_RETRYABLE_PROGRAMMING_ERRORS: tuple[type[BaseException], ...] = (
    TypeError,
    KeyError,
    AttributeError,
    ValueError,
    NameError,
    ImportError,
    IndexError,
    SyntaxError,
    ZeroDivisionError,
)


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


def with_site_entity_keys(
    record_store: RecordStore, task: Task, mode: str
) -> Task:
    """Inject site-scoped ``existing_entity_keys`` for full-mode plugin tasks.

    Only anchors belonging to ``task.site_id`` are loaded, never the global
    ``entity_latest`` table, so unrelated sites never pollute memory or cause
    cross-site incremental-skip mistakes.
    """
    if mode != "full":
        return task
    params = dict(task.params)
    params["existing_entity_keys"] = record_store.list_entity_keys(task.site_id)
    return task.model_copy(update={"params": params})


class LeaseHeartbeat:
    """Background lease-renewal heartbeat shared by long-running workers.

    Long tasks (slow network reads, heavy parsing) may exceed the default
    60-second lease TTL. This helper periodically renews the lease on a daemon
    thread while the handler runs, using its own SQLite connection so the
    worker's primary connection stays single-threaded. Losing ownership stops
    the heartbeat cleanly instead of crashing the worker pool.
    """

    def __init__(
        self,
        task_store: TaskStore,
        task: Task,
        lease_owner: str,
        *,
        extend_seconds: int,
        interval_seconds: float,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._task_store = task_store
        self._task = task
        self._lease_owner = lease_owner
        self._extend_seconds = int(extend_seconds)
        self._interval = max(0.01, float(interval_seconds))
        self._clock = clock
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._lost_ownership = False
        self.renewals = 0

    @property
    def lost_ownership(self) -> bool:
        """True when a renewal was fenced because another owner took the lease."""
        with self._lock:
            return self._lost_ownership

    def _now(self) -> datetime:
        if self._clock is not None:
            return utc_now(self._clock())
        return datetime.now(UTC)

    def _renew_once(self, store: TaskStore) -> bool:
        try:
            store.renew_lease(
                self._task.task_id,
                self._lease_owner,
                self._extend_seconds,
                now=self._now(),
            )
            return True
        except LeaseOwnershipError as exc:
            with self._lock:
                self._lost_ownership = True
            logger.warning(
                "lease heartbeat lost ownership for task %s: %s",
                self._task.task_id,
                exc,
            )
            return False
        except Exception as exc:  # noqa: BLE001 - heartbeat must never kill the worker
            logger.warning(
                "lease heartbeat renewal failed for task %s: %s: %s",
                self._task.task_id,
                type(exc).__name__,
                exc,
            )
            return True

    def _run(self) -> None:
        store: TaskStore = self._task_store
        owned_store: TaskStore | None = None
        db_path = getattr(self._task_store, "db_path", None)
        if db_path is not None:
            try:
                owned_store = TaskStore(db_path)
                store = owned_store
            except Exception:  # noqa: BLE001 - fall back to injected store
                owned_store = None
                store = self._task_store
        try:
            while not self._stop_event.wait(self._interval):
                if not self._renew_once(store):
                    break
                self.renewals += 1
        finally:
            if owned_store is not None:
                try:
                    owned_store.close()
                except Exception:  # noqa: BLE001 - closing a dead connection is a no-op
                    pass

    def start(self) -> LeaseHeartbeat:
        """Start the daemon heartbeat thread (idempotent)."""
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run,
                name=f"ygg-lease-{self._task.task_id[:8]}",
                daemon=True,
            )
            self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the heartbeat and wait for its thread to exit (idempotent)."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def __enter__(self) -> LeaseHeartbeat:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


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
    if len(result.next_tasks) > MAX_NEXT_TASKS_PER_EXECUTION:
        raise ContractViolationError(
            f"task {task.task_id!r} derived {len(result.next_tasks)} next_tasks, "
            f"exceeding the per-execution limit of {MAX_NEXT_TASKS_PER_EXECUTION}"
        )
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

    Non-retryable: HTTP 404/401/403 (:class:`NonRetryableError`), undeclared
    capability access, contract violations, lease ownership conflicts and
    obvious programming errors (``TypeError``/``KeyError``/``ValueError`` ...)
    whose root cause retrying will never fix. :class:`CircuitOpenError` is
    explicitly non-crashing and retried with controlled backoff; everything
    else (network blips, 429/5xx, transient plugin errors) is retryable.
    """
    if isinstance(exc, CircuitOpenError):
        return True
    return not isinstance(
        exc,
        (
            NonRetryableError,
            CapabilityNotDeclaredError,
            ContractViolationError,
            LeaseOwnershipError,
            *NON_RETRYABLE_PROGRAMMING_ERRORS,
        ),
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
    message = sanitize_error_message(exc)
    try:
        task_store.mark_failed(
            task.task_id, lease_owner, message, retryable=classify_error(exc), now=now
        )
    except LeaseOwnershipError as exc:
        logger.warning(
            "lease ownership lost for task %s; failure not recorded: %s",
            task.task_id,
            exc,
        )
        return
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
    already succeeded (loop prevention). Cross-site derivation is rejected with
    :class:`ContractViolationError` so a plugin can never enqueue work into
    another site's namespace.
    """
    if spec.site_id != parent_task.site_id:
        raise ContractViolationError(
            f"TaskSpec site_id {spec.site_id!r} does not match parent task site_id "
            f"{parent_task.site_id!r}"
        )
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

