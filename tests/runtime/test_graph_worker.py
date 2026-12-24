"""Offline tests for the GraphWorker against the shipped static-HTML target."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.graph import GraphWorker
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

