"""Offline tests for Watch artifact persistence and completion timestamps."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers._dispatch import persist_plugin_result
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

T0 = datetime(2026, 12, 27, 8, 0, 0, tzinfo=UTC)

CONNECTOR = '''"""Full connector returning raw artifacts via ctx.artifact_writer."""

from __future__ import annotations

from yggdrasil.contracts.plugin import PluginResult


def run(task, ctx):
    resp = ctx.http.get(task.target_url, impersonate="chrome")
    art = ctx.artifact_writer(
        resp.content,
        source_url=resp.url,
        content_type=resp.content_type or "text/html",
        http_status=resp.status_code,
    )
    return PluginResult(artifacts=[art], records=[])
'''


def _build_site(root: Path, site_id: str = "watch_art_demo") -> Path:
    site_dir = root / site_id
    site_dir.mkdir(parents=True)
    (site_dir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "site_id": site_id,
                "name": "Watch Art Demo",
                "version": "1.0",
                "mode": "full",
                "workers": ["watch"],
                "proxy_mode": "direct",
                "capabilities": ["http", "artifact_writer"],
                "rate_limit": {"requests_per_minute": 6000, "max_concurrency": 1},
                "export": {
                    "entry_worker": "watch",
                    "entry_action": "poll",
                    "default_sink": "json",
                    "extra_assets": [],
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (site_dir / "connector.py").write_text(CONNECTOR, encoding="utf-8")
    return site_dir


def _client(fake_transport) -> HTTPClient:
    return HTTPClient(
        requests_per_minute=6000,
        proxy_mode="direct",
        transport=fake_transport,
        impersonate_transport=fake_transport,
        sleeper=lambda _s: None,
        retry={"max_attempts": 1},
    )


def test_watch_persists_plugin_result_artifacts_and_events(tmp_path: Path) -> None:
    from yggdrasil.testing import FakeHTTPTransport

    sites_root = tmp_path / "sites"
    _build_site(sites_root)
    html = b"<html><body>douban raw snapshot</body></html>"
    fake = FakeHTTPTransport({"https://demo.test/rank": html})
    client = _client(fake)

    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites_root,
        http_client=client,
    )
    try:
        task = Task(
            task_id="t-art-1",
            site_id="watch_art_demo",
            worker_type="watch",
            action="poll",
            target_url="https://demo.test/rank",
            params={},
            idempotency_key="art:1",
            priority=10,
            next_run_at=T0,
            created_at=T0,
            updated_at=T0,
        )
        task_store.enqueue(task, now=T0)
        worker.run_once(now=T0)

        stored = task_store.get_task(task.task_id)
        assert stored is not None and stored.status == "succeeded"
        assert len(worker.last_artifacts) == 1
        saved = worker.last_artifacts[0]
        assert artifact_store.read_bytes(saved) == html
        assert (artifact_store.root / saved.storage_uri).is_file()
        # Raw bytes survived even though records list was empty (0 parsed items).
        assert record_store.list_by_site("watch_art_demo") == []
        saved_events = event_store.query(event_type="artifact_saved", site_id="watch_art_demo")
        assert len(saved_events) == 1
        assert saved_events[0].metadata["artifact_id"] == saved.artifact_id
        assert fake.calls[0]["impersonate"] == "chrome"
        assert fake.calls[0]["proxies"] == {"http": "", "https": "", "all": ""}
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()


def test_persist_plugin_result_with_artifact_store_saves_attached_bytes(tmp_path: Path) -> None:
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    event_store = EventStore(tmp_path / "events.db")
    task_store = TaskStore(tmp_path / "tasks.db")
    raw = b'{"items": []}'
    digest = hashlib.sha256(raw).hexdigest()
    art = Artifact(
        artifact_id="art-bytes-1",
        site_id="s",
        task_id="t1",
        content_type="application/json",
        content_hash=digest,
        byte_size=len(raw),
        storage_uri="s/2026-12-27/xx/art-bytes-1.json",
        fetched_at=T0,
    )
    object.__setattr__(art, "raw_bytes", raw)
    task = Task(
        task_id="t1", site_id="s", worker_type="watch", action="poll",
        idempotency_key="k1", next_run_at=T0, created_at=T0, updated_at=T0,
    )
    record_store = RecordStore(tmp_path / "records.db")
    try:
        from yggdrasil.contracts.plugin import PluginResult

        persist_plugin_result(
            PluginResult(artifacts=[art]),
            task=task,
            task_store=task_store,
            record_store=record_store,
            event_store=event_store,
            artifact_store=artifact_store,
            now=T0,
        )
        files = [p for p in artifact_store.root.rglob("*.json") if p.is_file()]
        assert len(files) == 1 and files[0].read_bytes() == raw
        assert len(event_store.query(event_type="artifact_saved")) == 1
    finally:
        task_store.close()
        event_store.close()


def test_mark_succeeded_uses_completion_time_from_clock(tmp_path: Path) -> None:
    from yggdrasil.testing import FakeHTTPTransport

    sites_root = tmp_path / "sites"
    _build_site(sites_root, "watch_clock_demo")
    clock_box = {"now": T0}
    fake = FakeHTTPTransport({"https://demo.test/rank": b"<html>ok</html>"})
    client = _client(fake)
    base_client_request = client.get

    def slow_get(*args, **kwargs):
        clock_box["now"] = T0 + timedelta(seconds=45)
        return base_client_request(*args, **kwargs)

    client.get = slow_get  # type: ignore[method-assign]
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites_root,
        http_client=client,
        clock=lambda: clock_box["now"],
    )
    try:
        task = Task(
            task_id="t-clock-1",
            site_id="watch_clock_demo",
            worker_type="watch",
            action="poll",
            target_url="https://demo.test/rank",
            idempotency_key="clock:1",
            next_run_at=T0,
            created_at=T0,
            updated_at=T0,
        )
        task_store.enqueue(task, now=T0)
        worker.run_once(now=None)
        stored = task_store.get_task(task.task_id)
        assert stored is not None and stored.status == "succeeded"
        assert stored.updated_at == T0 + timedelta(seconds=45)
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()


def test_mark_succeeded_without_injected_now_records_real_wall_clock(tmp_path: Path) -> None:
    from yggdrasil.testing import FakeHTTPTransport

    sites_root = tmp_path / "sites"
    _build_site(sites_root, "watch_wall_demo")
    fake = FakeHTTPTransport({"https://demo.test/rank": b"<html>ok</html>"})
    client = _client(fake)
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites_root,
        http_client=client,
    )
    try:
        old = datetime.now(UTC) - timedelta(hours=2)
        task = Task(
            task_id="t-wall-1",
            site_id="watch_wall_demo",
            worker_type="watch",
            action="poll",
            target_url="https://demo.test/rank",
            idempotency_key="wall:1",
            next_run_at=old,
            created_at=old,
            updated_at=old,
        )
        task_store.enqueue(task, now=old)
        before = datetime.now(UTC)
        worker.run_once(now=None)
        after = datetime.now(UTC)
        stored = task_store.get_task(task.task_id)
        assert stored is not None and stored.status == "succeeded"
        assert before <= stored.updated_at <= after
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()
