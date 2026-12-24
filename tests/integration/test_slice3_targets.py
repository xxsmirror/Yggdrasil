"""Slice 3 integration — validate the two shipped targets drive the core.

Both targets run fully offline: ``httpx.MockTransport`` serves fixtures, ``tmp_path``
holds the SQLite DBs, and an explicit UTC ``now`` controls timing (zero real
network, zero ``time.sleep``). This proves the architecture is generic: changing
a site's ``manifest.yaml``/``parser``/``connector`` adapts behaviour without
touching a single line of core runtime/storage code.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from yggdrasil.capabilities.http import HTTPClient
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
    "https://knowledge.test/start": (
        "<html><head><title>Start</title></head><body><h1>Start</h1>"
        '<a href="https://knowledge.test/alpha">alpha</a>'
        '<a href="https://knowledge.test/beta">beta</a>'
        "</body></html>"
    ),
    "https://knowledge.test/alpha": (
        "<html><head><title>Alpha</title></head><body><h1>Alpha</h1>"
        '<a href="https://knowledge.test/start">back</a>'
        "</body></html>"
    ),
    "https://knowledge.test/beta": (
        "<html><head><title>Beta</title></head><body><h1>Beta</h1>"
        '<a href="https://knowledge.test/start">back</a>'
        "</body></html>"
    ),
}


def _page_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, content=PAGES[str(request.url)].encode("utf-8"),
        headers={"Content-Type": "text/html"},
    )


def test_target_a_static_html_graph_traversal(tmp_path: Path) -> None:
    """Target A (lite/graph): 3 interlinked pages crawl once, loops deduped."""
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    client = HTTPClient(transport=httpx.MockTransport(_page_handler))
    try:
        task_store.enqueue(
            Task(
                task_id="seed", site_id="target_static_html", worker_type="graph",
                action="fetch_page", target_url="https://knowledge.test/start",
                params={}, idempotency_key="page:https://knowledge.test/start", priority=50,
                next_run_at=NOW, created_at=NOW, updated_at=NOW,
            ),
            now=NOW,
        )
        worker = GraphWorker(
            task_store=task_store, artifact_store=artifact_store,
            record_store=record_store, event_store=event_store,
            sites_dir=SITES, http_client=client,
        )
        processed = worker.run_until_empty(max_tasks=50, now=NOW)
        assert len(processed) == 3
        assert task_store.count_by_status("succeeded") == 3
        assert task_store.count_by_status("dead_letter") == 0
        assert len(record_store.list_by_site("target_static_html")) == 3
        assert list((tmp_path / "artifacts").rglob("*.html"))
    finally:
        client.close()
        task_store.close()
        record_store.close()


API = "https://rank.test/api"
ROUND1 = [
    {"items": [{"id": "x", "value": 1, "url": "https://rank.test/x"},
               {"id": "y", "value": 2, "url": "https://rank.test/y"}],
     "next_cursor": "p2"},
    {"items": [{"id": "z", "value": 3, "url": "https://rank.test/z"}], "next_cursor": None},
]
ROUND2 = [dict(p, items=[dict(i) for i in p["items"]]) for p in ROUND1]
ROUND3 = [
    {"items": [{"id": "x", "value": 1, "url": "https://rank.test/x"},
               {"id": "y", "value": 2, "url": "https://rank.test/y"}],
     "next_cursor": "p2"},
    {"items": [{"id": "z", "value": 33, "url": "https://rank.test/z"}], "next_cursor": None},
]


def _make_api_handler():
    state: dict[str, object] = {"queue": []}

    def handler(request: httpx.Request) -> httpx.Response:
        queue = state["queue"]  # type: ignore[assignment]
        if not queue:
            return httpx.Response(200, content=b'{"items": [], "next_cursor": null}')
        page = queue.pop(0)  # type: ignore[arg-type]
        return httpx.Response(
            200, content=json.dumps(page).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )

    return handler, state


def _enqueue_watch(task_store: TaskStore, round_index: int) -> None:
    task_store.enqueue(
        Task(
            task_id=f"w{round_index}", site_id="target_paginated_api",
            worker_type="watch", action="poll", target_url=API, params={},
            idempotency_key=f"round:{round_index}", priority=10,
            next_run_at=NOW, created_at=NOW, updated_at=NOW,
        ),
        now=NOW,
    )


def test_target_b_paginated_api_watch_diffing(tmp_path: Path) -> None:
    """Target B (full/watch): 3 rounds -> 3 diffs, 0 diffs, 1 diff + 1 graph task."""
    handler, state = _make_api_handler()
    client = HTTPClient(transport=httpx.MockTransport(handler))
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    try:
        worker = WatchWorker(
            task_store=task_store, artifact_store=artifact_store,
            record_store=record_store, event_store=event_store,
            sites_dir=SITES, http_client=client,
        )

        def diffs() -> int:
            return len(event_store.query(event_type="diff_detected"))

        def graph_tasks() -> int:
            return len(task_store.list_tasks(worker_type="graph"))

        state["queue"] = list(ROUND1)  # type: ignore[assignment]
        _enqueue_watch(task_store, 1)
        assert worker.run_once(now=NOW) is not None
        assert diffs() == 3
        assert graph_tasks() == 0

        state["queue"] = list(ROUND2)  # type: ignore[assignment]
        _enqueue_watch(task_store, 2)
        assert worker.run_once(now=NOW) is not None
        assert diffs() == 3
        assert graph_tasks() == 0

        state["queue"] = list(ROUND3)  # type: ignore[assignment]
        _enqueue_watch(task_store, 3)
        assert worker.run_once(now=NOW) is not None
        assert diffs() == 4
        assert graph_tasks() == 1
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()

        event_store.close()
