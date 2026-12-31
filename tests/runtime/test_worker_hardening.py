"""Offline tests for Slice 12C worker hardening (H1 / M3 / M6)."""

from __future__ import annotations

import sys
import threading
import types
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml

from yggdrasil.capabilities.http import HTTPClient, HTTPResponse
from yggdrasil.contracts.errors import LeaseOwnershipError
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)

_LITE_PARSER = (
    "from yggdrasil.contracts.plugin import PluginResult\n"
    "def parse(artifact, raw_bytes):\n"
    "    return PluginResult()\n"
)

_SIMPLE_CONNECTOR = (
    "from yggdrasil.contracts.plugin import PluginResult\n"
    "def run(task, ctx):\n"
    "    return PluginResult()\n"
)

_GATED_CONNECTOR = (
    "from yggdrasil.contracts.plugin import PluginResult\n"
    "def run(task, ctx):\n"
    "    import _ygg_gate\n"
    "    _ygg_gate.event.wait(2.0)\n"
    "    return PluginResult()\n"
)

_ARTIFACT_CONNECTOR = (
    "from yggdrasil.contracts.plugin import EventSpec, PluginResult\n"
    "def run(task, ctx):\n"
    "    art = ctx.artifact_writer(\n"
    "        b'%PDF-1.4 demo payload',\n"
    "        source_url=task.target_url,\n"
    "        content_type='application/pdf',\n"
    "        ext='.pdf',\n"
    "    )\n"
    "    return PluginResult(\n"
    "        artifacts=[art],\n"
    "        events=[EventSpec(event_type='custom', message='plugin event', metadata={'k': 'v'})],\n"
    "    )\n"
)


def _write_site(
    root: Path,
    site_id: str,
    *,
    mode: str,
    worker: str,
    capabilities: list[str],
    code: str,
    filename: str,
) -> None:
    site_dir = root / site_id
    site_dir.mkdir(parents=True)
    (site_dir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "site_id": site_id,
                "name": site_id,
                "version": "1.0",
                "mode": mode,
                "workers": [worker],
                "proxy_mode": "direct",
                "capabilities": capabilities,
                "rate_limit": {"requests_per_minute": 6000, "max_concurrency": 1},
                "export": {
                    "entry_worker": worker,
                    "entry_action": "poll",
                    "default_sink": "json",
                    "extra_assets": [],
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (site_dir / filename).write_text(code, encoding="utf-8")


class _SpyTaskStore:
    """Delegating TaskStore wrapper whose renew_lease is thread-safe & observable."""

    db_path = None  # forces LeaseHeartbeat to call our renew_lease in-thread

    def __init__(self, inner: TaskStore, renewed: threading.Event | None = None) -> None:
        self._inner = inner
        self._renewed = renewed
        self.renew_count = 0

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def renew_lease(self, task_id: str, lease_owner: str, extend_seconds: int, *, now=None) -> None:
        self.renew_count += 1
        if self._renewed is not None:
            self._renewed.set()


class _LeaseLostStore(_SpyTaskStore):
    def mark_succeeded(self, *args, **kwargs):
        raise LeaseOwnershipError("lease taken over")

    def mark_failed(self, *args, **kwargs):
        raise LeaseOwnershipError("lease taken over")


def _enqueue(store: TaskStore, site_id: str, worker: str, task_id: str) -> Task:
    task = Task(
        task_id=task_id,
        site_id=site_id,
        worker_type=worker,
        action="poll",
        target_url="https://demo.test/page",
        params={},
        idempotency_key=f"k:{task_id}",
        priority=10,
        next_run_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    store.enqueue(task, now=NOW)
    return task


def test_watch_lite_non_ok_response_is_never_succeeded(tmp_path: Path) -> None:
    """M3: 401/403 lite responses must not be saved as a healthy snapshot."""

    class _FakeHttp:
        def get(self, url: str, **kwargs) -> HTTPResponse:
            return HTTPResponse(
                url=url, status_code=403, content=b"<html>forbidden</html>"
            )

    sites = tmp_path / "sites"
    _write_site(
        sites,
        "lite_demo",
        mode="lite",
        worker="watch",
        capabilities=["http", "rate_limit", "retry"],
        code=_LITE_PARSER,
        filename="parser.py",
    )
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites,
        http_client=_FakeHttp(),
    )
    try:
        task = _enqueue(task_store, "lite_demo", "watch", "t-lite-403")
        worker.run_once(now=NOW)
        stored = task_store.get_task(task.task_id)
        assert stored.status == "dead_letter"
        assert not any(p.is_file() for p in artifact_store.root.rglob("*"))
        assert event_store.query(event_type="artifact_saved") == []
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_watch_lite_http_client_403_marks_dead_letter(tmp_path: Path) -> None:
    """M3: real HTTPClient 403 raises NonRetryableError -> dead_letter."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"blocked")

    sites = tmp_path / "sites"
    _write_site(
        sites,
        "lite_http_demo",
        mode="lite",
        worker="watch",
        capabilities=["http", "rate_limit", "retry"],
        code=_LITE_PARSER,
        filename="parser.py",
    )
    client = HTTPClient(
        transport=httpx.MockTransport(handler),
        retry={"max_attempts": 1},
        breaker={"threshold": 10},
        sleeper=lambda _s: None,
    )
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites,
        http_client=client,
    )
    try:
        task = _enqueue(task_store, "lite_http_demo", "watch", "t-lite-403-http")
        worker.run_once(now=NOW)
        assert task_store.get_task(task.task_id).status == "dead_letter"
        assert not any(p.is_file() for p in artifact_store.root.rglob("*"))
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()


def test_watch_long_task_heartbeat_renews_lease(tmp_path: Path) -> None:
    """H1: heartbeat renews the lease while a slow plugin blocks."""
    gate = threading.Event()
    sys.modules["_ygg_gate"] = types.SimpleNamespace(event=gate)
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "heartbeat_demo",
        mode="full",
        worker="watch",
        capabilities=[],
        code=_GATED_CONNECTOR,
        filename="connector.py",
    )
    inner_store = TaskStore(tmp_path / "tasks.db")
    spy_store = _SpyTaskStore(inner_store, renewed=gate)
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=spy_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites,
        lease_ttl_seconds=30,
        lease_renew_seconds=0.01,
    )
    try:
        task = _enqueue(inner_store, "heartbeat_demo", "watch", "t-heartbeat")
        worker.run_once(now=datetime.now(UTC))
        assert spy_store.renew_count >= 1
        assert inner_store.get_task(task.task_id).status == "succeeded"
    finally:
        sys.modules.pop("_ygg_gate", None)
        inner_store.close()
        record_store.close()
        event_store.close()


def test_watch_run_once_survives_lost_lease_success_and_failure(tmp_path: Path) -> None:
    """H1: LeaseOwnershipError never escapes run_once or breaks the pool."""
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "lease_lost_demo",
        mode="full",
        worker="watch",
        capabilities=[],
        code=_SIMPLE_CONNECTOR,
        filename="connector.py",
    )
    inner_store = TaskStore(tmp_path / "tasks.db")
    spy_store = _LeaseLostStore(inner_store)
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=spy_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites,
        lease_owner="w-original",
    )
    try:
        task = _enqueue(inner_store, "lease_lost_demo", "watch", "t-lost-ok")
        returned = worker.run_once(now=NOW)
        assert returned is not None and returned.task_id == task.task_id
        stored = inner_store.get_task(task.task_id)
        assert stored.status == "leased"  # taken-over task state untouched
        assert stored.lease_owner == "w-original"
    finally:
        inner_store.close()
        record_store.close()
        event_store.close()


def test_watch_run_once_survives_lost_lease_on_failure_path(tmp_path: Path) -> None:
    """H1: mark_failed_safe swallowing LeaseOwnershipError protects the pool."""
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "lease_lost_fail_demo",
        mode="full",
        worker="watch",
        capabilities=[],
        code=(
            "from yggdrasil.contracts.plugin import PluginResult\n"
            "def run(task, ctx):\n"
            "    raise RuntimeError('plugin boom')\n"
        ),
        filename="connector.py",
    )
    inner_store = TaskStore(tmp_path / "tasks.db")
    spy_store = _LeaseLostStore(inner_store)
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=spy_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites,
        lease_owner="w-original",
    )
    try:
        task = _enqueue(inner_store, "lease_lost_fail_demo", "watch", "t-lost-fail")
        returned = worker.run_once(now=NOW)
        assert returned is not None and returned.task_id == task.task_id
        stored = inner_store.get_task(task.task_id)
        assert stored.status == "leased"
        assert stored.lease_owner == "w-original"
    finally:
        inner_store.close()
        record_store.close()
        event_store.close()


def test_graph_worker_persists_plugin_artifacts_and_events(tmp_path: Path) -> None:
    """M6: GraphWorker persists artifacts/events returned by plugins."""
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "graph_art_demo",
        mode="full",
        worker="graph",
        capabilities=["http", "artifact_writer"],
        code=_ARTIFACT_CONNECTOR,
        filename="connector.py",
    )
    client = HTTPClient(retry={"max_attempts": 1}, sleeper=lambda _s: None)
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = GraphWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites,
        http_client=client,
    )
    try:
        task = _enqueue(task_store, "graph_art_demo", "graph", "t-graph-art")
        worker.run_once(now=NOW)
        stored = task_store.get_task(task.task_id)
        assert stored.status == "succeeded"
        assert len(worker.last_artifacts) == 1
        saved = worker.last_artifacts[0]
        assert artifact_store.read_bytes(saved) == b"%PDF-1.4 demo payload"
        assert (artifact_store.root / saved.storage_uri).is_file()
        artifact_events = event_store.query(
            event_type="artifact_saved", site_id="graph_art_demo"
        )
        assert len(artifact_events) == 1
        assert artifact_events[0].metadata["artifact_id"] == saved.artifact_id
        plugin_events = event_store.query(event_type="custom", site_id="graph_art_demo")
        assert len(plugin_events) == 1
        assert plugin_events[0].message == "plugin event"
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()


def test_worker_pool_survives_lease_ownership_error(tmp_path: Path, monkeypatch) -> None:
    """H1: a fenced task commit must not crash the concurrent worker pool."""
    from yggdrasil.runtime.runner import PoolStats, run_worker_pool

    sites = tmp_path / "sites"
    _write_site(
        sites,
        "pool_lease_demo",
        mode="full",
        worker="watch",
        capabilities=[],
        code=_SIMPLE_CONNECTOR,
        filename="connector.py",
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = TaskStore(data_dir / "tasks.db")
    try:
        _enqueue(store, "pool_lease_demo", "watch", "t-pool-1")
        _enqueue(store, "pool_lease_demo", "watch", "t-pool-2")
    finally:
        store.close()

    def _lost(self, *args, **kwargs):
        raise LeaseOwnershipError("lease expired and taken over")

    monkeypatch.setattr(TaskStore, "mark_succeeded", _lost)
    stats = run_worker_pool(
        "watch", data_dir, sites, concurrency=2, now=NOW
    )
    assert stats == PoolStats(processed=2, succeeded=0, failed=2)


def test_graph_run_once_survives_lost_lease(tmp_path: Path) -> None:
    """H1: GraphWorker run_once also terminates safely on lost lease."""
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "graph_lease_lost_demo",
        mode="full",
        worker="graph",
        capabilities=[],
        code=_SIMPLE_CONNECTOR,
        filename="connector.py",
    )
    inner_store = TaskStore(tmp_path / "tasks.db")
    spy_store = _LeaseLostStore(inner_store)
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = GraphWorker(
        task_store=spy_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites,
        lease_owner="g-original",
    )
    try:
        task = _enqueue(inner_store, "graph_lease_lost_demo", "graph", "t-graph-lost")
        returned = worker.run_once(now=NOW)
        assert returned is not None and returned.task_id == task.task_id
        stored = inner_store.get_task(task.task_id)
        assert stored.status == "leased"
        assert stored.lease_owner == "g-original"
    finally:
        inner_store.close()
        record_store.close()
        event_store.close()
