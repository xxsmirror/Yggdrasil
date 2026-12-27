"""Offline tests for the hackernews_ranks full plugin."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_plugin
from yggdrasil.runtime.workers._dispatch import execute_plugin
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

SITES_DIR = Path(__file__).resolve().parents[1]
ROOT = SITES_DIR.parent.parent
PLUGIN = load_plugin(SITES_DIR.parent, "hackernews_ranks")

STORY_ITEMS = {
    101: {
        "id": 101, "title": "Show HN: A tiny SQLite", "url": "https://example.com/sqlite",
        "score": 241, "by": "alice", "descendants": 57, "time": 1700000000,
        "type": "story",
    },
    102: {"id": 102, "deleted": True},
    103: {"id": 103, "dead": True, "title": "Dead story", "score": 999},
    104: {"id": 104, "title": "Ask HN: Best testing tools?", "score": 88,
          "by": "bob", "descendants": 32, "time": 1700000120, "type": "story"},
    105: "not-a-dict",
    106: {"id": 106, "title": "Release v2", "url": "https://example.com/v2",
          "score": 45, "by": "carol", "descendants": 4, "time": 1700000200, "type": "story"},
}


def _task(board: str = "top", limit: int = 30, task_id: str = "task-hn-top") -> Task:
    now = datetime.now(UTC)
    return Task(
        task_id=task_id,
        site_id="hackernews_ranks",
        worker_type="watch",
        action=f"poll_{board}",
        target_url=f"https://hacker-news.firebaseio.com/v0/{board}stories.json",
        params={"board": board, "limit": limit},
        idempotency_key=f"test-hn-{task_id}",
        priority=50,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )


def _ctx(items: dict[int, object], ids: list[int], calls: list[str] | None = None) -> GatedCapabilityContext:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if calls is not None:
            calls.append(url)
        if url.endswith(("/topstories.json", "/beststories.json")):
            return httpx.Response(200, json=ids)
        prefix = "https://hacker-news.firebaseio.com/v0/item/"
        if url.startswith(prefix):
            item_id = int(url[len(prefix):].removesuffix(".json"))
            return httpx.Response(200, json=items.get(item_id))
        return httpx.Response(404, json={"error": "not found"})

    return GatedCapabilityContext(
        declared=PLUGIN["manifest"].capabilities,
        providers={
            "http": lambda: HTTPClient(
                transport=httpx.MockTransport(handler), retry={"max_attempts": 1}
            )
        },
    )


@pytest.fixture
def site_id() -> str:
    return 'hackernews_ranks'


def test_plugin_loads(site_id: str) -> None:
    manifest = PLUGIN["manifest"]
    assert manifest.site_id == site_id
    assert manifest.mode == "full"
    assert manifest.capabilities == ["http", "rate_limit", "retry"]
    assert [(s.action, s.interval_seconds, s.params["board"]) for s in manifest.schedules] == [
        ("poll_top", 1800, "top"),
        ("poll_best", 7200, "best"),
    ]


def test_full_has_connector(site_id: str) -> None:
    assert PLUGIN["connector"] is not None
    assert PLUGIN["parser"] is None


def test_no_forbidden_imports(site_id: str) -> None:
    """Generated plugin stays inside the AST import boundary."""
    linter_path = ROOT / "tests" / "architecture" / "_linter.py"
    spec = importlib.util.spec_from_file_location("_site_linter", linter_path)
    assert spec is not None and spec.loader is not None
    linter = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = linter
    spec.loader.exec_module(linter)
    scan_file = linter.scan_file

    for name in ("parser.py", "connector.py"):
        path = SITES_DIR.parent / site_id / name
        if path.is_file():
            assert scan_file(path.resolve()) == []


def test_run_multi_step_fetch() -> None:
    calls: list[str] = []
    ctx = _ctx(STORY_ITEMS, [101, 102, 103, 104, 105, 106, 107], calls)
    result = execute_plugin(
        "full",
        task=_task(),
        ctx=ctx,
        parser=None,
        connector=PLUGIN["connector"],
    )
    assert calls == [
        "https://hacker-news.firebaseio.com/v0/topstories.json",
        "https://hacker-news.firebaseio.com/v0/item/101.json",
        "https://hacker-news.firebaseio.com/v0/item/102.json",
        "https://hacker-news.firebaseio.com/v0/item/103.json",
        "https://hacker-news.firebaseio.com/v0/item/104.json",
        "https://hacker-news.firebaseio.com/v0/item/105.json",
        "https://hacker-news.firebaseio.com/v0/item/106.json",
        "https://hacker-news.firebaseio.com/v0/item/107.json",
    ]
    records = result.records
    assert len(records) == 3
    assert [r.data["rank"] for r in records] == [1, 2, 3]
    assert [r.entity_key for r in records] == ["hn:top:101", "hn:top:104", "hn:top:106"]
    assert [r.data["metric_value"] for r in records] == [241, 88, 45]

    required = {
        "board", "rank", "title", "url", "metric_name", "metric_value",
        "summary", "tags", "extra",
    }
    for record in records:
        assert record.schema_id == "ranking.item"
        assert record.schema_version == "1.0"
        assert record.artifact_id is None
        assert len(record.content_hash) == 64
        assert required <= set(record.data)
        assert record.data["board"] == "top"
        assert record.data["metric_name"] == "points"
        assert isinstance(record.data["tags"], list)

    assert records[0].data["url"] == "https://example.com/sqlite"
    assert records[0].data["extra"] == {"by": "alice", "descendants": 57, "hn_time": 1700000000}
    assert records[1].data["url"] == "https://news.ycombinator.com/item?id=104"
    assert records[1].data["extra"]["by"] == "bob"


def test_run_best_board_and_limit() -> None:
    ctx = _ctx(STORY_ITEMS, [101, 104, 106])
    result = execute_plugin(
        "full",
        task=_task(board="best", limit=2, task_id="task-hn-best"),
        ctx=ctx,
        parser=None,
        connector=PLUGIN["connector"],
    )
    assert [r.entity_key for r in result.records] == ["hn:best:101", "hn:best:104"]
    assert all(r.data["board"] == "best" for r in result.records)


def test_watch_diff(tmp_path: Path) -> None:
    task_store = TaskStore(tmp_path / "tasks.sqlite3")
    record_store = RecordStore(tmp_path / "records.sqlite3")
    event_store = EventStore(tmp_path / "records.sqlite3")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    state = {"items": dict(STORY_ITEMS), "ids": [101, 104]}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("topstories.json"):
            return httpx.Response(200, json=state["ids"])
        item_id = int(path.rsplit("/", 1)[-1].removesuffix(".json"))
        return httpx.Response(200, json=state["items"].get(item_id))

    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=SITES_DIR.parent,
        http_client=HTTPClient(
            transport=httpx.MockTransport(handler), retry={"max_attempts": 1}
        ),
    )
    now = datetime.now(UTC)
    task_store.enqueue(_task(task_id="task-hn-watch"), now=now)
    assert worker.run_once(now=now) is not None
    first_records = {
        r.entity_key: r
        for r in reversed(record_store.list_by_site("hackernews_ranks"))
    }
    assert set(first_records) == {"hn:top:101", "hn:top:104"}

    state["ids"] = [101, 106, 104]
    state["items"][101] = {**STORY_ITEMS[101], "score": 300}
    state["items"][106] = {**STORY_ITEMS[106], "score": 150}
    first_event_count = len(event_store.query(event_type="diff_detected"))
    assert first_event_count == 2

    task_store.enqueue(_task(task_id="task-hn-watch-2"), now=now)
    later = datetime.now(UTC) + timedelta(seconds=1)
    assert worker.run_once(now=later) is not None
    second_records = {}
    for record in record_store.list_by_site("hackernews_ranks"):
        second_records.setdefault(record.entity_key, record)
    assert set(second_records) == {"hn:top:101", "hn:top:104", "hn:top:106"}
    assert second_records["hn:top:101"].data["metric_value"] == 300
    assert second_records["hn:top:101"].content_hash != first_records["hn:top:101"].content_hash
    assert second_records["hn:top:104"].data["rank"] == 3
    assert second_records["hn:top:104"].content_hash != first_records["hn:top:104"].content_hash
    assert second_records["hn:top:106"].data["rank"] == 2

    events = event_store.query(site_id="hackernews_ranks", event_type="diff_detected")
    assert len(events) == first_event_count + 3
    seen_first = {e.metadata["entity_key"] for e in events if e.metadata.get("first_seen")}
    seen_changed = {e.metadata["entity_key"] for e in events if not e.metadata.get("first_seen")}
    assert seen_first == {"hn:top:101", "hn:top:104", "hn:top:106"}
    assert seen_changed == {"hn:top:101", "hn:top:104"}
    task_store.close()
    record_store.close()
