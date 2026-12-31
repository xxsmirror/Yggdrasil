"""Graph worker — claims ``worker_type="graph"`` tasks and crawls the graph.

Execution modes (from the site manifest):
* ``lite``: the worker fetches ``task.target_url`` through the gated
  ``ctx.http`` capability, persists the raw bytes via :class:`ArtifactStore`,
  then calls ``parser.parse(artifact, raw_bytes)``.
* ``full``: the worker delegates acquisition to ``connector.run(task, ctx)``.

Discovered ``next_tasks`` are converted into full :class:`Task` objects with
``parent_task_id`` set to the current task and enqueued with
``dedupe_succeeded=True`` — this yields natural graph-traversal deduplication
and loop prevention without any explicit visited-set.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from yggdrasil.capabilities.retry import NonRetryableError
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.errors import LeaseOwnershipError
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_and_assemble
from yggdrasil.runtime.workers._dispatch import (
    LeaseHeartbeat,
    execute_plugin,
    mark_artifacts_diagnostic,
    mark_failed_safe,
    new_id,
    persist_plugin_artifacts,
    persist_plugin_result,
    utc_now,
)
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

logger = logging.getLogger(__name__)


class GraphWorker:
    """Crawls the link graph for ``worker_type="graph"`` tasks."""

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
        self._lease_owner = lease_owner or f"graph-{new_id()}"
        self._lease_ttl = lease_ttl_seconds
        self._lease_renew_interval = (
            float(lease_renew_seconds)
            if lease_renew_seconds is not None
            else max(1.0, lease_ttl_seconds / 3.0)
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
        heartbeat: LeaseHeartbeat | None = None,
    ) -> None:
        """Execute one claimed graph task end-to-end."""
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
        execution_task = task
        if manifest.mode == "full" and task.action == "crawl":
            anchors = self._record_store.list_entity_latest(
                site_id=task.site_id, limit=1_000_000
            )
            params = dict(task.params)
            params["existing_entity_keys"] = [anchor.entity_key for anchor in anchors]
            execution_task = task.model_copy(update={"params": params})
        lite_artifact: Artifact | None = None
        if manifest.mode == "lite":
            resp = ctx.http.get(task.target_url or "")  # type: ignore[union-attr]
            if not resp.ok:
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
            result = execute_plugin(
                "full",
                task=execution_task,
                ctx=ctx,
                parser=plugin["parser"],
                connector=plugin["connector"],
            )

        def _record_writer(rec: Record) -> None:
            self._record_store.save(
                rec,
                pool=manifest.pool,
                archetype=manifest.archetype_for(rec.schema_id),
            )

        persist_plugin_result(
            result,
            task=execution_task,
            task_store=self._task_store,
            record_store=self._record_store,
            event_store=self._event_store,
            record_writer=_record_writer,
            now=now,
        )
        # Persist plugin-returned artifacts (and those saved via ctx.artifact_writer)
        # exactly like WatchWorker so nothing is silently dropped (M6).
        merged: dict[str, Artifact] = {}
        for art in [*writer_saved, *result.artifacts]:
            merged.setdefault(art.artifact_id, art)
        plugin_artifacts = persist_plugin_artifacts(
            list(merged.values()),
            artifact_store=self._artifact_store,
            task=execution_task,
            event_store=self._event_store,
            now=now,
        )
        self.last_artifacts = (
            ([lite_artifact] if lite_artifact is not None else []) + plugin_artifacts
        )
        self._current_artifact_uris.extend(a.storage_uri for a in self.last_artifacts)
        if not result.records:
            mark_artifacts_diagnostic(self._artifact_store, self._current_artifact_uris)
        if heartbeat is not None:
            heartbeat.stop()
        self._task_store.mark_succeeded(task.task_id, self._lease_owner, now=now)

    def run_once(self, now: datetime | None = None) -> Task | None:
        """Claim and process a single graph task (or return ``None`` when idle)."""
        ts = utc_now(now)
        task = self._task_store.claim_next(
            "graph",
            self._lease_owner,
            lease_ttl_seconds=self._lease_ttl,
            now=ts,
            site_id=self._site_id,
        )
        if task is None:
            return None
        heartbeat = self._start_heartbeat(task)
        try:
            self._process(task, ts, heartbeat=heartbeat)
        except LeaseOwnershipError as exc:
            logger.warning(
                "graph task %s lease lost; abandoning result: %s",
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
        """Process graph tasks until the queue is empty or ``max_tasks`` reached.

        Uses a single fixed ``now`` so tasks discovered mid-run (enqueued with
        ``next_run_at = now``) remain immediately eligible — letting a full
        graph traversal drain in one call.
        """
        processed: list[Task] = []
        for _ in range(max(0, max_tasks)):
            task = self.run_once(now=now)
            if task is None:
                break
            processed.append(task)
        return processed
