"""Offline tests for the GraphWorker against the shipped static-HTML target."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

REPO_ROOT = Path(__file__).resolve().parents[2]
SITES = REPO_ROOT / "sites"
NOW = datetime(2026, 1, 1, tzinfo=UTC)

PAGES = {
    "https://site.test/page1": (
        "<html><head><title>Page One</title></head><body>"
        "<h1>Page One</h1><p>intro</p>"
        '<a href="https://site.test/page2">two</a>'
        '<a href="https://site.test/page3">three</a>'
        "</body></html>"
    ),
    "https://site.test/page2": (
        "<html><head><title>Page Two</title></head><body>"
        "<h1>Page Two</h1><p>back</p>"
        '<a href="https://site.test/page1">one</a>'
        "</body></html>"
    ),
    "https://site.test/page3": (
        "<html><head><title>Page Three</title></head><body>"
        "<h1>Page Three</h1><p>back</p>"
        '<a href="https://site.test/page1">one</a>'
        "</body></html>"
    ),
}


def _handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, content=PAGES[str(request.url)].encode("utf-8"),
        headers={"Content-Type": "text/html"},
    )


def _enqueue(task_store: TaskStore, url: str) -> None:
    task_store.enqueue(
        Task(
            task_id="seed-" + url.rsplit("/", 1)[-1],
            site_id="target_static_html",
            worker_type="graph",
            action="fetch_page",
            target_url=url,
            params={},
            idempotency_key=f"page:{url}",
            priority=50,
            next_run_at=NOW,
            created_at=NOW,
            updated_at=NOW,
        ),
        now=NOW,
    )


class _Env:
    """Bundle of stores + worker for a single test."""

    def __init__(self, tmp_path: Path, client: HTTPClient) -> None:
        self.task_store = TaskStore(tmp_path / "tasks.db")
        self.record_store = RecordStore(tmp_path / "records.db")
        self.event_store = EventStore(tmp_path / "events.db")
        self.artifact_store = ArtifactStore(tmp_path / "artifacts")
        self.worker = GraphWorker(
            task_store=self.task_store, artifact_store=self.artifact_store,
            record_store=self.record_store, event_store=self.event_store,
            sites_dir=SITES, http_client=client,
        )

    def close(self, client: HTTPClient) -> None:
        client.close()
        self.task_store.close()
        self.record_store.close()
        self.event_store.close()


def test_graph_traversal_drains_and_dedupes(tmp_path: Path) -> None:
    client = HTTPClient(transport=httpx.MockTransport(_handler))
    env = _Env(tmp_path, client)
    try:
        _enqueue(env.task_store, "https://site.test/page1")
        processed = env.worker.run_until_empty(max_tasks=50, now=NOW)
        assert len(processed) == 3  # page1, page2, page3 — no infinite loop
        assert env.task_store.count_by_status("succeeded") == 3
        assert env.task_store.count_by_status("dead_letter") == 0
        assert len(env.record_store.list_by_site("target_static_html")) == 3
        assert env.task_store.count_all() == 3  # back-link to page1 deduped
    finally:
        env.close(client)


def _write_capture_site(sites_dir: Path, site_id: str, worker: str) -> None:
    d = sites_dir / site_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.yaml").write_text(
        f"site_id: {site_id}\n"
        f"name: {site_id}\n"
        'version: "1.0"\n'
        "mode: full\n"
        f"workers: [{worker}]\n"
        "capabilities: []\n"
        "external_bins: []\n"
        "rate_limit:\n"
        "  requests_per_minute: 100\n"
        "  max_concurrency: 2\n"
        "default_sinks: [json]\n"
        "export:\n"
        f"  entry_worker: {worker}\n"
        "  entry_action: capture\n"
        "  default_sink: json\n"
        "  extra_assets: []\n"
        "schedules: []\n",
        encoding="utf-8",
    )
    (d / "connector.py").write_text(
        "from datetime import UTC, datetime\n"
        "from yggdrasil.contracts.plugin import PluginResult\n"
        "from yggdrasil.contracts.record import Record\n"
        "def run(task, ctx):\n"
        "    keys = list(task.params.get('existing_entity_keys') or [])\n"
        "    now = datetime.now(UTC)\n"
        "    return PluginResult(records=[Record(\n"
        "        record_id='capture-' + task.site_id, site_id=task.site_id,\n"
        "        task_id=task.task_id, schema_id='capture.item',\n"
        "        schema_version='1.0', entity_key='capture:' + task.site_id,\n"
        "        content_hash='c' * 64, data={'seen_keys': keys},\n"
        "        extracted_at=now,\n"
        "    )])\n",
        encoding="utf-8",
    )


def test_full_mode_entity_keys_are_site_scoped_for_graph_and_watch(
    tmp_path: Path,
) -> None:
    sites = tmp_path / "sites"
    _write_capture_site(sites, "site_a", "graph")
    _write_capture_site(sites, "site_b", "graph")
    _write_capture_site(sites, "site_w", "watch")
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    try:
        for sid, keys in (
            ("site_a", ["a-2", "a-1"]),
            ("site_b", ["b-1"]),
            ("site_w", ["w-1"]),
        ):
            for key in keys:
                record_store.save(
                    Record(
                        record_id=f"seed-{sid}-{key}",
                        site_id=sid,
                        task_id="seed",
                        schema_id="seed.item",
                        schema_version="1.0",
                        entity_key=key,
                        content_hash="b" * 64,
                        data={"title": key},
                        extracted_at=NOW,
                    )
                )

        graph = GraphWorker(
            task_store=task_store,
            artifact_store=artifact_store,
            record_store=record_store,
            event_store=event_store,
            sites_dir=sites,
        )
        task_store.enqueue(
            Task(
                task_id="g1",
                site_id="site_a",
                worker_type="graph",
                action="capture",
                params={},
                idempotency_key="g1",
                priority=10,
                next_run_at=NOW,
                created_at=NOW,
                updated_at=NOW,
            ),
            now=NOW,
        )
        assert graph.run_once(now=NOW) is not None
        captured_a = next(
            r for r in record_store.list_by_site("site_a", limit=10)
            if r.entity_key == "capture:site_a"
        )
        assert captured_a.data["seen_keys"] == ["a-1", "a-2"]

        watch = WatchWorker(
            task_store=task_store,
            artifact_store=artifact_store,
            record_store=record_store,
            event_store=event_store,
            sites_dir=sites,
        )
        task_store.enqueue(
            Task(
                task_id="w1",
                site_id="site_w",
                worker_type="watch",
                action="capture",
                params={},
                idempotency_key="w1",
                priority=10,
                next_run_at=NOW,
                created_at=NOW,
                updated_at=NOW,
            ),
            now=NOW,
        )
        assert watch.run_once(now=NOW) is not None
        captured_w = next(
            r for r in record_store.list_by_site("site_w", limit=10)
            if r.entity_key == "capture:site_w"
        )
        assert captured_w.data["seen_keys"] == ["w-1"]
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_graph_worker_skips_non_graph_tasks(tmp_path: Path) -> None:
    client = HTTPClient(transport=httpx.MockTransport(_handler))
    env = _Env(tmp_path, client)
    try:
        env.task_store.enqueue(
            Task(
                task_id="w1", site_id="target_static_html", worker_type="watch",
                action="poll", target_url="https://site.test/page1", params={},
                idempotency_key="w1", priority=10, next_run_at=NOW,
                created_at=NOW, updated_at=NOW,
            ),
            now=NOW,
        )
        assert env.worker.run_once(now=NOW) is None  # watch task not claimed
        assert env.task_store.count_by_status("pending") == 1
    finally:
        env.close(client)

