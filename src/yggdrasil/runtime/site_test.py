"""Single-site on-demand check (pure Python, reusable by CLI and future UI).

``run_site_test`` executes one action of a site plugin with its real
``manifest.yaml`` (proxy_mode, rate limits, capability gating) while keeping all
task / record / event state in isolated temporary SQLite stores — it NEVER
writes to the production ``tasks.db`` / ``records.db`` / ``events.db`` queue and
is never limited by scheduler time-bucket idempotency. Raw snapshots, debug
reports and temporary SQLite ledgers all land inside one isolated temporary run
directory — never in production ``data_dir/artifacts`` or ``data_dir/debug``.
"""

from __future__ import annotations

import json
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from yggdrasil.contracts.errors import SitePluginError
from yggdrasil.contracts.plugin import SiteManifest
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_manifest
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.runtime.workers.media import MediaWorker
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore


@dataclass
class SiteTestReport:
    """Outcome of a single-site check (safe to serialize to UI or JSON)."""

    site_id: str
    action: str
    worker_type: str
    proxy_mode: str
    ok: bool
    status: str
    elapsed_seconds: float
    records: list[Record] = field(default_factory=list)
    artifact_paths: list[Path] = field(default_factory=list)
    error: str | None = None
    debug_path: Path | None = None


class _TrackingArtifactStore(ArtifactStore):
    """ArtifactStore that explicitly records every artifact saved in this run."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.saved: list[Any] = []

    def save(self, *args: Any, **kwargs: Any) -> Any:
        artifact = super().save(*args, **kwargs)
        self.saved.append(artifact)
        return artifact

    def save_from_path(self, *args: Any, **kwargs: Any) -> Any:
        artifact = super().save_from_path(*args, **kwargs)
        self.saved.append(artifact)
        return artifact

    def commit_file(self, *args: Any, **kwargs: Any) -> Any:
        artifact = super().commit_file(*args, **kwargs)
        self.saved.append(artifact)
        return artifact


def resolve_action_target(
    manifest: SiteManifest,
    action: str | None = None,
    target_url: str | None = None,
    params: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any], str]:
    """Resolve ``(action, target_url, params, worker_type)`` from a manifest.

    Explicit arguments win; otherwise the first matching ``schedules[]`` entry
    (or ``schedules[0]`` when ``action`` is omitted) supplies defaults, falling
    back to ``export.entry_action`` / ``export.entry_worker``.
    """
    resolved_action = action or (
        manifest.schedules[0].action if manifest.schedules else manifest.export.entry_action
    )
    match = next(
        (s for s in manifest.schedules if s.action == resolved_action and s.enabled),
        next((s for s in manifest.schedules if s.action == resolved_action), None),
    )
    resolved_url = target_url if target_url is not None else (match.target_url if match else None)
    resolved_params = (
        dict(params) if params is not None else (dict(match.params) if match else {})
    )
    worker_type = match.worker if match else (manifest.export.entry_worker or manifest.workers[0])
    if worker_type not in ("watch", "graph", "media"):
        raise SitePluginError(f"unsupported worker_type {worker_type!r} for site {manifest.site_id!r}")
    return resolved_action, resolved_url, resolved_params, worker_type


def _build_site_http_client(
    manifest: SiteManifest,
    *,
    transport: Any | None,
    impersonate_transport: Any | None,
    clock: Any | None,
    sleeper: Any | None,
) -> Any:
    from yggdrasil.capabilities.http import HTTPClient

    return HTTPClient(
        requests_per_minute=manifest.rate_limit.requests_per_minute,
        max_concurrency=manifest.rate_limit.max_concurrency,
        proxy_mode=manifest.proxy_mode,
        transport=transport,
        impersonate_transport=impersonate_transport,
        clock=clock,
        sleeper=sleeper,
    )


def run_site_test(
    site_id: str,
    action: str | None = None,
    *,
    save_debug: bool = False,
    sites_dir: str | Path = "sites",
    data_dir: str | Path = ".ygg_data",
    transport: Any | None = None,
    impersonate_transport: Any | None = None,
    http_client: Any | None = None,
    clock: Any | None = None,
    sleeper: Any | None = None,
    now: datetime | None = None,
    work_dir: str | Path | None = None,
) -> SiteTestReport:
    """Run one site action immediately in isolation and return a structured report.

    Offline tests may inject ``transport`` / ``impersonate_transport`` (or a full
    ``http_client``); when a transport is injected and ``sleeper`` is omitted, a
    no-op sleeper is used so tests never wait on real rate-limit intervals.
    """
    manifest = load_manifest(sites_dir, site_id)
    resolved_action, resolved_url, resolved_params, worker_type = resolve_action_target(
        manifest, action=action
    )
    offline = transport is not None or impersonate_transport is not None
    eff_sleeper = sleeper if sleeper is not None else ((lambda _s: None) if offline else None)

    # Every side effect of a site check (snapshots, debug report, temporary
    # SQLite ledgers) lives inside one isolated run directory and NEVER inside
    # the production data_dir/artifacts or data_dir/debug trees (L8).
    if work_dir is not None:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
    isolation_root = Path(
        tempfile.mkdtemp(
            prefix="ygg_site_test_",
            dir=str(work_dir) if work_dir is not None else None,
        )
    )
    artifact_store = _TrackingArtifactStore(isolation_root / "artifacts")

    owns_client = http_client is None
    client = http_client or _build_site_http_client(
        manifest,
        transport=transport,
        impersonate_transport=impersonate_transport,
        clock=clock,
        sleeper=eff_sleeper,
    )

    start = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    task = Task(
        task_id=uuid.uuid4().hex,
        site_id=site_id,
        worker_type=worker_type,  # type: ignore[arg-type]
        action=resolved_action,
        target_url=resolved_url,
        params=resolved_params,
        idempotency_key=f"site-test:{site_id}:{resolved_action}:{uuid.uuid4().hex}",
        priority=10,
        status="pending",
        attempt=0,
        max_attempts=1,
        next_run_at=start,
        created_at=start,
        updated_at=start,
    )

    worker_cls = {"watch": WatchWorker, "graph": GraphWorker, "media": MediaWorker}[worker_type]
    records: list[Record] = []
    stored_status = "unknown"
    error: str | None = None
    elapsed = 0.0
    worker: Any | None = None
    task_store = record_store = event_store = None
    try:
        task_store = TaskStore(isolation_root / "tasks.db")
        record_store = RecordStore(isolation_root / "records.db")
        event_store = EventStore(isolation_root / "events.db")
        task_store.enqueue(task, now=start)
        worker = worker_cls(
            task_store=task_store,
            artifact_store=artifact_store,
            record_store=record_store,
            event_store=event_store,
            sites_dir=sites_dir,
            http_client=client,
            clock=clock,
            sleeper=eff_sleeper,
        )
        t0 = time.perf_counter()
        try:
            worker.run_once(now=start)
        finally:
            elapsed = time.perf_counter() - t0
        stored = task_store.get_task(task.task_id)
        stored_status = stored.status if stored is not None else "unknown"
        error = stored.last_error if stored is not None and stored.status != "succeeded" else None
        records = record_store.list_by_site(site_id, limit=10**9)
    except Exception as exc:  # noqa: BLE001 - surfaced in report, never silently dropped
        stored_status = "error"
        error = f"{type(exc).__name__}: {exc}"
    finally:
        for store in (task_store, record_store, event_store):
            if store is not None:
                store.close()
        if owns_client and hasattr(client, "close"):
            client.close()

    artifact_paths: list[Path] = []
    seen_paths: set[Path] = set()
    tracked_artifacts = [
        *artifact_store.saved,
        *(getattr(worker, "last_artifacts", None) or []),
    ]
    for art in tracked_artifacts:
        candidate = artifact_store.root.joinpath(*PurePosixPath(art.storage_uri).parts).resolve()
        if candidate.is_file() and candidate not in seen_paths:
            seen_paths.add(candidate)
            artifact_paths.append(candidate)

    ok = stored_status == "succeeded" and error is None
    debug_path: Path | None = None
    if save_debug:
        debug_dir = isolation_root / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        stamp = (now.astimezone(UTC) if now is not None else datetime.now(UTC)).strftime(
            "%Y%m%dT%H%M%S"
        )
        debug_path = debug_dir / f"{site_id}_{resolved_action}_{stamp}_{task.task_id[:8]}.json"
        debug_path.write_text(
            json.dumps(
                {
                    "site_id": site_id,
                    "action": resolved_action,
                    "worker_type": worker_type,
                    "proxy_mode": manifest.proxy_mode,
                    "status": stored_status,
                    "ok": ok,
                    "error": error,
                    "elapsed_seconds": elapsed,
                    "record_count": len(records),
                    "records": [r.model_dump(mode="json") for r in records],
                    "artifact_paths": [str(p) for p in artifact_paths],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    # Drop temporary SQLite ledgers but keep artifacts/debug reports reachable
    # at the returned paths (all inside the isolated run directory).
    for db_name in ("tasks.db", "records.db", "events.db"):
        for suffix in ("", "-wal", "-shm"):
            try:
                (isolation_root / f"{db_name}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass
    if not any(isolation_root.iterdir()):
        try:
            isolation_root.rmdir()
        except OSError:
            pass

    return SiteTestReport(
        site_id=site_id,
        action=resolved_action,
        worker_type=worker_type,
        proxy_mode=manifest.proxy_mode,
        ok=ok,
        status=stored_status,
        elapsed_seconds=elapsed,
        records=records,
        artifact_paths=artifact_paths,
        error=error,
        debug_path=debug_path,
    )
