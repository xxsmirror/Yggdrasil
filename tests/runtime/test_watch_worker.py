"""Offline tests for the WatchWorker state-diffing against the shipped API target."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

REPO_ROOT = Path(__file__).resolve().parents[2]
SITES = REPO_ROOT / "sites"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
API = "https://api.test/items"

# Each round is a list of pages; each page is {"items": [...], "next_cursor": ...}.
ROUND1 = [
    {"items": [{"id": "a", "value": 10, "url": "https://api.test/a"},
               {"id": "b", "value": 20, "url": "https://api.test/b"}],
     "next_cursor": "p2"},
    {"items": [{"id": "c", "value": 30, "url": "https://api.test/c"}], "next_cursor": None},
]
ROUND2 = [dict(p, items=[dict(i) for i in p["items"]]) for p in ROUND1]
ROUND3 = [
    {"items": [{"id": "a", "value": 10, "url": "https://api.test/a"},
               {"id": "b", "value": 20, "url": "https://api.test/b"}],
     "next_cursor": "p2"},
    {"items": [{"id": "c", "value": 99, "url": "https://api.test/c"}], "next_cursor": None},
]


def _make_handler():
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


class _Env:
    def __init__(self, tmp_path: Path, client: HTTPClient) -> None:
        self.task_store = TaskStore(tmp_path / "tasks.db")
        self.record_store = RecordStore(tmp_path / "records.db")
        self.event_store = EventStore(tmp_path / "events.db")
        self.artifact_store = ArtifactStore(tmp_path / "artifacts")
        self.worker = WatchWorker(
            task_store=self.task_store, artifact_store=self.artifact_store,
            record_store=self.record_store, event_store=self.event_store,
            sites_dir=SITES, http_client=client,
        )

    def close(self, client: HTTPClient) -> None:
        client.close()
        self.task_store.close()
        self.record_store.close()
        self.event_store.close()


def _enqueue_watch(task_store: TaskStore, round_index: int) -> None:
    task_store.enqueue(
        Task(
            task_id=f"watch-{round_index}", site_id="target_paginated_api",
            worker_type="watch", action="poll", target_url=API, params={},
            idempotency_key=f"watch:round:{round_index}", priority=10,
            next_run_at=NOW, created_at=NOW, updated_at=NOW,
        ),
        now=NOW,
    )


def test_watch_diffing_across_three_rounds(tmp_path: Path) -> None:
    handler, state = _make_handler()
    client = HTTPClient(transport=httpx.MockTransport(handler))
    env = _Env(tmp_path, client)
    try:
        def diffs() -> int:
            return len(env.event_store.query(event_type="diff_detected"))

        def graph_tasks() -> int:
            return len(env.task_store.list_tasks(worker_type="graph"))

        # Round 1 — all three items first-seen -> 3 diffs, no graph tasks.
        state["queue"] = list(ROUND1)  # type: ignore[assignment]
        _enqueue_watch(env.task_store, 1)
        assert env.worker.run_once(now=NOW) is not None
        assert diffs() == 3
        assert graph_tasks() == 0

        # Round 2 — nothing changed -> 0 new diffs.
        state["queue"] = list(ROUND2)  # type: ignore[assignment]
        _enqueue_watch(env.task_store, 2)
        assert env.worker.run_once(now=NOW) is not None
        assert diffs() == 3
        assert graph_tasks() == 0

        # Round 3 — item c changed -> exactly 1 new diff + 1 derived graph task.
        state["queue"] = list(ROUND3)  # type: ignore[assignment]
        _enqueue_watch(env.task_store, 3)
        assert env.worker.run_once(now=NOW) is not None
        assert diffs() == 4
        assert graph_tasks() == 1
        graph = env.task_store.list_tasks(worker_type="graph")
        assert graph[0].params.get("entity_key") == "c"
    finally:
        env.close(client)


def test_watch_content_hash_idempotency_key(tmp_path: Path) -> None:
    """Same entity changing content twice must enqueue TWO graph tasks.

    The idempotency key now includes content_hash, so a second content
    change produces a different key and is NOT deduplicated.
    """
    handler, state = _make_handler()
    client = HTTPClient(transport=httpx.MockTransport(handler))
    env = _Env(tmp_path, client)
    try:
        # Round 1: entity "a" first-seen with value=10.
        state["queue"] = [  # type: ignore[assignment]
            {"items": [{"id": "a", "value": 10, "url": "https://api.test/a"}],
             "next_cursor": None}
        ]
        _enqueue_watch(env.task_store, 1)
        env.worker.run_once(now=NOW)
        assert len(env.task_store.list_tasks(worker_type="graph")) == 0  # first sight, no graph task

        # Round 2: entity "a" changes to value=20 -> 1 diff + 1 graph task.
        state["queue"] = [  # type: ignore[assignment]
            {"items": [{"id": "a", "value": 20, "url": "https://api.test/a"}],
             "next_cursor": None}
        ]
        _enqueue_watch(env.task_store, 2)
        env.worker.run_once(now=NOW)
        graph_tasks = env.task_store.list_tasks(worker_type="graph")
        assert len(graph_tasks) == 1
        assert graph_tasks[0].params.get("entity_key") == "a"

        # Round 3: entity "a" changes AGAIN to value=30 -> must enqueue a 2nd graph task.
        state["queue"] = [  # type: ignore[assignment]
            {"items": [{"id": "a", "value": 30, "url": "https://api.test/a"}],
             "next_cursor": None}
        ]
        _enqueue_watch(env.task_store, 3)
        env.worker.run_once(now=NOW)
        graph_tasks = env.task_store.list_tasks(worker_type="graph")
        assert len(graph_tasks) == 2, (
            "second content change must produce a new graph task "
            "(idempotency key includes content_hash)"
        )

        # Verify the two graph tasks have different idempotency keys.
        keys = {t.idempotency_key for t in graph_tasks}
        assert len(keys) == 2, f"expected 2 distinct keys, got {keys}"
    finally:
        env.close(client)

