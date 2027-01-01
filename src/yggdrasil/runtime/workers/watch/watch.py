"""Watch worker — claims ``worker_type="watch"`` tasks and diffs state.

Execution modes mirror the graph worker (``lite`` fetch+parse, ``full``
connector), but the defining capability is **state diffing**: before writing
each :class:`Record`, the worker consults
:meth:`RecordStore.latest(site_id, entity_key)` and only persists the record
(and appends a ``diff_detected`` event) when the entity is seen for the first
time or its ``content_hash`` changed. Unchanged entities are skipped silently —
no noisy alerts.

When a *real change* is detected (entity existed before with a different hash),
the worker derives a ``worker_type="graph"`` task targeting that entity and
enqueues it — demonstrating cross-workshop dispatch purely through the
:class:`TaskStore` ledger (no direct worker import).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from yggdrasil.capabilities.retry import NonRetryableError
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.config import default_lease_ttl_seconds
from yggdrasil.contracts.errors import LeaseOwnershipError
from yggdrasil.contracts.event import Event
from yggdrasil.contracts.plugin import SiteManifest, TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_and_assemble
from yggdrasil.runtime.workers._dispatch import (
    LeaseHeartbeat,
    _enqueue_spec,
    execute_plugin,
    mark_artifacts_diagnostic,
    mark_failed_safe,
    new_id,
    persist_plugin_artifacts,
    persist_plugin_result,
    utc_now,
    with_site_entity_keys,
)
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

logger = logging.getLogger(__name__)


def _coerce_bool(value: Any, default: bool = False) -> bool:
    """Interpret bool/string/number task params deterministically."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _fetch_details_enabled(manifest: SiteManifest, task: Task) -> bool:
    """Resolve the explicit ``fetch_details`` switch (task params win)."""
    if "fetch_details" in task.params:
        return _coerce_bool(task.params.get("fetch_details"), default=False)
    return bool(manifest.fetch_details)


class WatchWorker:
    """Watches a stream and emits diffs for changed entities."""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        artifact_store: ArtifactStore,
        record_store: RecordStore,
        event_store: EventStore,
        sites_dir: str | Path,
        http_client: Any | None = None,
        clock: Any | None = None,
        sleeper: Any | None = None,
        lease_owner: str | None = None,
        lease_ttl_seconds: int | None = None,
        lease_renew_seconds: float | None = None,
        site_id: str | None = None,
    ) -> None:
        self._task_store = task_store
        self._artifact_store = artifact_store
        self._record_store = record_store
        self._event_store = event_store
        self._sites_dir = Path(sites_dir)
        self._http_client = http_client
        self._clock = clock
        self._sleeper = sleeper
        self._site_id = site_id
        self._lease_owner = lease_owner or f"watch-{new_id()}"
        self._lease_ttl = (
            lease_ttl_seconds
            if lease_ttl_seconds is not None
            else default_lease_ttl_seconds()
        )
        self._lease_renew_interval = (
            float(lease_renew_seconds)
            if lease_renew_seconds is not None
            else max(1.0, self._lease_ttl / 3.0)
        )
        self.last_artifacts: list[Artifact] = []
        self._current_artifact_uris: list[str] = []

    def _start_heartbeat(self, task: Task) -> LeaseHeartbeat:
        """Start background lease renewal for long-running tasks (H1)."""
        heartbeat = LeaseHeartbeat(
            self._task_store,
            task,
            self._lease_owner,
            extend_seconds=self._lease_ttl,
            interval_seconds=self._lease_renew_interval,
            clock=self._clock,
        )
        return heartbeat.start()

    def _save_with_diff(
        self,
        record: Record,
        *,
        parent_task: Task,
        now: datetime,
        manifest: SiteManifest | None = None,
        derive_graph: bool = True,
    ) -> None:
        """Persist ``record`` only on first sight or content change.

        First occurrence -> record + ``diff_detected`` event, no derived task.
        Real change (existed with a different hash) -> record + event + a
        derived ``graph`` task for the entity (cross-workshop dispatch) only
        when ``derive_graph`` is enabled (the explicit ``fetch_details``
        switch; default off for daily ranking boards).
        No change -> silent skip.

        Diff lookup prefers the permanent ``entity_latest`` anchor so pruning
        archived rows from ``records`` never causes false first-sight diffs.
        """
        if manifest is not None:
            record = record.model_copy(
                update={
                    "pool": manifest.pool,
                    "archetype": manifest.archetype_for(record.schema_id),
                }
            )
        anchor = self._record_store.latest_anchor(
            record.site_id, record.entity_key, schema_id=record.schema_id
        )
        if anchor is None:
            anchor = self._record_store.latest_anchor(
                record.site_id, record.entity_key
            )
        existing = None
        if anchor is not None:
            existing_hash: str | None = anchor.content_hash
            seen_before = True
        else:
            existing = self._record_store.latest(record.site_id, record.entity_key)
            existing_hash = existing.content_hash if existing is not None else None
            seen_before = existing is not None
        if seen_before and existing_hash == record.content_hash:
            return  # unchanged -> silent skip, no noise

        self._record_store.save(record)
        self._event_store.append(
            Event(
                event_id=new_id(),
                event_type="diff_detected",
                severity="info",
                site_id=record.site_id,
                task_id=record.task_id,
                message=f"diff detected for entity {record.entity_key!r}",
                metadata={
                    "entity_key": record.entity_key,
                    "schema_id": record.schema_id,
                    "first_seen": not seen_before,
                },
                created_at=record.extracted_at,
            )
        )
        # Derive a graph task only on a *real change* (not first sight) and only
        # when ``fetch_details`` is explicitly enabled. Dispatch is via the
        # TaskStore ledger — watch never imports the graph worker.
        if seen_before and derive_graph:
            target_url = record.data.get("url") if isinstance(record.data, dict) else None
            spec = TaskSpec(
                site_id=record.site_id,
                worker_type="graph",
                action="fetch_entity",
                target_url=str(target_url) if target_url else None,
                params={"entity_key": record.entity_key},
                idempotency_key=f"watch:{record.site_id}:{record.entity_key}:{record.content_hash}",
                priority=50,
            )
            _enqueue_spec(
                spec, parent_task=parent_task, task_store=self._task_store, now=now
            )


    def _artifact_writer_for(
        self, task: Task, now: datetime, sink: list[Artifact]
    ) -> Callable[..., Artifact]:
        """Build the ``ctx.artifact_writer`` callback backed by ArtifactStore."""

        def _write(
            data: bytes,
            *,
            source_url: str | None = None,
            content_type: str = "application/octet-stream",
            site_id: str | None = None,
            task_id: str | None = None,
            http_status: int | None = None,
            etag: str | None = None,
            fetched_at: datetime | None = None,
            ext: str = "",
            artifact_id: str | None = None,
        ) -> Artifact:
            saved = self._artifact_store.save(
                artifact_id=artifact_id or new_id(),
                site_id=site_id or task.site_id,
                task_id=task_id or task.task_id,
                data=data,
                content_type=content_type or "application/octet-stream",
                source_url=source_url,
                http_status=http_status,
                etag=etag,
                fetched_at=fetched_at or now,
                ext=ext,
            )
            sink.append(saved)
            self._current_artifact_uris.append(saved.storage_uri)
            return saved

        return _write

    def _process(
        self,
        task: Task,
        now: datetime,
        *,
        fixed_now: datetime | None = None,
        heartbeat: LeaseHeartbeat | None = None,
    ) -> None:
        """Execute one claimed watch task end-to-end with diff-aware saving."""
        self.last_artifacts = []
        self._current_artifact_uris = []
        writer_saved: list[Artifact] = []
        manifest, plugin, ctx = load_and_assemble(
            self._sites_dir,
            task.site_id,
            artifact_writer=self._artifact_writer_for(task, now, writer_saved),
            http_client=self._http_client,
            clock=self._clock,
            sleeper=self._sleeper,
        )
        lite_artifact: Artifact | None = None
        if manifest.mode == "lite":
            resp = ctx.http.get(task.target_url or "")  # type: ignore[union-attr]
            if not resp.ok:
                # Never persist a 401/403 anti-bot page or other non-2xx body as
                # a healthy snapshot (M3).
                raise NonRetryableError(
                    f"HTTP {resp.status_code} for {task.target_url or resp.url}"
                )
            raw = resp.content
            lite_artifact = self._artifact_store.save(
                artifact_id=new_id(),
                site_id=task.site_id,
                task_id=task.task_id,
                data=raw,
                content_type=resp.content_type or "text/html",
                source_url=resp.url,
                http_status=resp.status_code,
                etag=resp.etag,
                fetched_at=now,
            )
            self._current_artifact_uris.append(lite_artifact.storage_uri)
            result = execute_plugin(
                "lite",
                task=task,
                ctx=ctx,
                parser=plugin["parser"],
                connector=plugin["connector"],
                artifact=lite_artifact,
                raw_bytes=raw,
            )
        else:
            execution_task = with_site_entity_keys(
                self._record_store, task, manifest.mode
            )
            result = execute_plugin(
                "full",
                task=execution_task,
                ctx=ctx,
                parser=plugin["parser"],
                connector=plugin["connector"],
            )

        fetch_details = _fetch_details_enabled(manifest, task)

        def _record_writer(rec: Record) -> None:
            self._save_with_diff(
                rec,
                parent_task=task,
                now=now,
                manifest=manifest,
                derive_graph=fetch_details,
            )

        persist_plugin_result(
            result,
            task=task,
            task_store=self._task_store,
            record_store=self._record_store,
            event_store=self._event_store,
            record_writer=_record_writer,
            now=now,
        )
        merged: dict[str, Artifact] = {}
        for art in [*writer_saved, *result.artifacts]:
            merged.setdefault(art.artifact_id, art)
        plugin_artifacts = persist_plugin_artifacts(
            list(merged.values()),
            artifact_store=self._artifact_store,
            task=task,
            event_store=self._event_store,
            now=now,
        )
        self.last_artifacts = (
            ([lite_artifact] if lite_artifact is not None else []) + plugin_artifacts
        )
        self._current_artifact_uris.extend(a.storage_uri for a in self.last_artifacts)
        if not result.records:
            # Zero parsed records: keep raw snapshots longer as diagnostic evidence.
            mark_artifacts_diagnostic(self._artifact_store, self._current_artifact_uris)

        if self._clock is not None:
            done_at = utc_now(self._clock())
        elif fixed_now is not None:
            done_at = fixed_now
        else:
            done_at = utc_now(None)
        if heartbeat is not None:
            heartbeat.stop()
        self._task_store.mark_succeeded(task.task_id, self._lease_owner, now=done_at)

    def run_once(self, now: datetime | None = None) -> Task | None:
        """Claim and process a single watch task (or return ``None`` when idle)."""
        ts = utc_now(now)
        task = self._task_store.claim_next(
            "watch",
            self._lease_owner,
            lease_ttl_seconds=self._lease_ttl,
            now=ts,
            site_id=self._site_id,
        )
        if task is None:
            return None
        fixed_now = utc_now(now) if now is not None else None
        heartbeat = self._start_heartbeat(task)
        try:
            self._process(task, ts, fixed_now=fixed_now, heartbeat=heartbeat)
        except LeaseOwnershipError as exc:
            logger.warning(
                "watch task %s lease lost; abandoning result: %s",
                task.task_id,
                exc,
            )
        except Exception as exc:  # noqa: BLE001 - classified & recorded below
            mark_failed_safe(
                self._task_store,
                task,
                self._lease_owner,
                exc,
                now=ts,
                artifact_store=self._artifact_store,
                storage_uris=self._current_artifact_uris,
            )
        finally:
            heartbeat.stop()
        return task

    def run_until_empty(
        self,
        max_tasks: int = 1000,
        now: datetime | None = None,
    ) -> list[Task]:
        """Process watch tasks until empty or ``max_tasks`` reached."""
        processed: list[Task] = []
        for _ in range(max(0, max_tasks)):
            task = self.run_once(now=now)
            if task is None:
                break
            processed.append(task)
        return processed
