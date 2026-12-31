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

from datetime import datetime
from pathlib import Path
from typing import Any

from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_and_assemble
from yggdrasil.runtime.workers._dispatch import (
    execute_plugin,
    mark_failed_safe,
    new_id,
    persist_plugin_result,
    utc_now,
)
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore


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

    def _process(self, task: Task, now: datetime) -> None:
        """Execute one claimed graph task end-to-end."""
        manifest, plugin, ctx = load_and_assemble(
            self._sites_dir,
            task.site_id,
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
