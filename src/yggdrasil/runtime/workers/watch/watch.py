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

from datetime import datetime
from pathlib import Path
from typing import Any

from yggdrasil.contracts.event import Event
from yggdrasil.contracts.plugin import TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_and_assemble
from yggdrasil.runtime.workers._dispatch import (
    _enqueue_spec,
    execute_plugin,
    mark_failed_safe,
    new_id,
    persist_plugin_result,
    utc_now,
)
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore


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
        lease_ttl_seconds: int = 60,
    ) -> None:
        self._task_store = task_store
        self._artifact_store = artifact_store
        self._record_store = record_store
        self._event_store = event_store
        self._sites_dir = Path(sites_dir)
        self._http_client = http_client
        self._clock = clock
        self._sleeper = sleeper
        self._lease_owner = lease_owner or f"watch-{new_id()}"
        self._lease_ttl = lease_ttl_seconds

    def _save_with_diff(
        self,
        record: Record,
        *,
        parent_task: Task,
        now: datetime,
    ) -> None:
        """Persist ``record`` only on first sight or content change.

        First occurrence -> record + ``diff_detected`` event, no derived task.
        Real change (existed with a different hash) -> record + event + a
        derived ``graph`` task for the entity (cross-workshop dispatch).
        No change -> silent skip.
        """
        existing = self._record_store.latest(record.site_id, record.entity_key)
        if existing is not None and existing.content_hash == record.content_hash:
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
                    "first_seen": existing is None,
                },
                created_at=record.extracted_at,
            )
        )
        # Derive a graph task only on a *real change* (not first sight), so the
        # graph workshop re-fetches the changed entity. Dispatch is via the
        # TaskStore ledger — watch never imports the graph worker.
        if existing is not None:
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


    def _process(self, task: Task, now: datetime) -> None:
        """Execute one claimed watch task end-to-end with diff-aware saving."""
        manifest, plugin, ctx = load_and_assemble(
            self._sites_dir,
            task.site_id,
            http_client=self._http_client,
            clock=self._clock,
            sleeper=self._sleeper,
        )
        if manifest.mode == "lite":
            resp = ctx.http.get(task.target_url or "")  # type: ignore[union-attr]
            raw = resp.content
            artifact = self._artifact_store.save(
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
            result = execute_plugin(
                "lite",
                task=task,
                ctx=ctx,
                parser=plugin["parser"],
                connector=plugin["connector"],
                artifact=artifact,
                raw_bytes=raw,
            )
        else:
            result = execute_plugin(
                "full",
                task=task,
                ctx=ctx,
                parser=plugin["parser"],
                connector=plugin["connector"],
            )

        def _record_writer(rec: Record) -> None:
            self._save_with_diff(rec, parent_task=task, now=now)

        persist_plugin_result(
            result,
            task=task,
            task_store=self._task_store,
            record_store=self._record_store,
            event_store=self._event_store,
            record_writer=_record_writer,
            now=now,
        )
        self._task_store.mark_succeeded(task.task_id, self._lease_owner, now=now)

    def run_once(self, now: datetime | None = None) -> Task | None:
        """Claim and process a single watch task (or return ``None`` when idle)."""
        ts = utc_now(now)
        task = self._task_store.claim_next(
            "watch", self._lease_owner, lease_ttl_seconds=self._lease_ttl, now=ts
        )
        if task is None:
            return None
        try:
            self._process(task, ts)
        except Exception as exc:  # noqa: BLE001 - classified & recorded below
            mark_failed_safe(self._task_store, task, self._lease_owner, exc, now=ts)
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
