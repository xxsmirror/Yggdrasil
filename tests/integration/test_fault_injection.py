"""Slice 4 fault-injection drills — all offline, deterministic, zero sleeps.

Five production-failure scenarios, each driven by ``tmp_path`` stores, mock
transports and an explicit UTC clock (never ``time.sleep``, never the network):

1. process crash + zombie-task reclamation + stale-submit fencing,
2. transient 503 -> retry_wait -> success after backoff,
3. persistent failure -> dead_letter isolation (no infinite spin),
4. large-file mid-download disconnect -> Range resume + lease keep-alive,
5. disk-space safety valve + 403/429 circuit-breaker fast-fail.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.capabilities.retry import CircuitOpenError, NonRetryableError
from yggdrasil.contracts.errors import LeaseOwnershipError
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.runtime.workers.media import MediaWorker, ResumableDownloader
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

REPO_ROOT = Path(__file__).resolve().parents[2]
SITES = REPO_ROOT / "sites"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
PAGE = "https://fault.test/start"
PAGE_HTML = "<html><head><title>Fault</title></head><body><h1>Fault</h1></body></html>"


def _graph_env(tmp_path: Path, handler) -> tuple[GraphWorker, TaskStore, RecordStore, EventStore, HTTPClient]:
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    client = HTTPClient(
        transport=httpx.MockTransport(handler),
        retry={"max_attempts": 1, "base_delay": 1.0},
        breaker={"threshold": 100},
        sleeper=lambda _s: None,
    )
    worker = GraphWorker(
        task_store=task_store, artifact_store=artifact_store,
        record_store=record_store, event_store=event_store,
        sites_dir=SITES, http_client=client, lease_owner="fault-graph",
    )
    return worker, task_store, record_store, event_store, client


def _close_graph(worker: GraphWorker, task_store: TaskStore, record_store: RecordStore,
                 event_store: EventStore, client: HTTPClient) -> None:
    client.close()
    task_store.close()
    record_store.close()
    event_store.close()


def _enqueue_graph(task_store: TaskStore, task_id: str, max_attempts: int = 3) -> None:
    task_store.enqueue(
        Task(
            task_id=task_id, site_id="target_static_html", worker_type="graph",
            action="fetch_page", target_url=PAGE, params={},
            idempotency_key=f"page:{PAGE}", priority=50, max_attempts=max_attempts,
            next_run_at=NOW, created_at=NOW, updated_at=NOW,
        ),
        now=NOW,
    )


# -- Drill 1: crash, zombie reclamation, stale-submit fencing -----------------


def test_drill1_crash_zombie_reclaim_and_stale_submit_fencing(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=PAGE_HTML.encode("utf-8"),
                              headers={"Content-Type": "text/html"})

    worker_b, task_store, record_store, event_store, client = _graph_env(tmp_path, handler)
    try:
        _enqueue_graph(task_store, "crash-1")

        # Worker A claims the task ... then the process dies without reporting.
        claimed_by_a = task_store.claim_next("graph", "worker-A", lease_ttl_seconds=60, now=NOW)
        assert claimed_by_a is not None
        assert claimed_by_a.attempt == 1
        assert claimed_by_a.lease_owner == "worker-A"

        # Lease expires; worker B reclaims the zombie and completes the task.
        processed = worker_b.run_once(now=NOW + timedelta(seconds=61))
        assert processed is not None
        assert processed.lease_owner == "fault-graph"  # re-leased to B
        assert task_store.get_task(processed.task_id).status == "succeeded"

        # The resurrected Worker A tries to submit late -> fenced out.
        with pytest.raises(LeaseOwnershipError):
            task_store.mark_succeeded(processed.task_id, "worker-A", now=NOW + timedelta(seconds=62))
        # B's own (already-successful) late submit is fenced too: the task is
        # no longer leased, so fencing is enforced on terminal state as well.
        with pytest.raises(LeaseOwnershipError):
            task_store.mark_succeeded(processed.task_id, "fault-graph", now=NOW + timedelta(seconds=62))
        assert task_store.get_task(processed.task_id).status == "succeeded"
    finally:
        _close_graph(worker_b, task_store, record_store, event_store, client)


# -- Drill 2: transient 503 -> retry_wait -> success --------------------------


def test_drill2_transient_503_retries_after_backoff_then_succeeds(tmp_path: Path) -> None:
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(503, content=b"try later")
        return httpx.Response(200, content=PAGE_HTML.encode("utf-8"),
                              headers={"Content-Type": "text/html"})

    worker, task_store, record_store, event_store, client = _graph_env(tmp_path, handler)
    try:
        _enqueue_graph(task_store, "flaky-1")
        first = worker.run_once(now=NOW)
        assert first is not None
        task = task_store.get_task(first.task_id)
        assert task.status == "retry_wait"  # backoff scheduled at NOW+30s
        assert task.next_run_at == NOW + timedelta(seconds=30)
        assert task.attempt == 1

        # Too early: not claimable yet.
        assert worker.run_once(now=NOW + timedelta(seconds=29)) is None

        # Backoff elapsed: second attempt succeeds.
        second = worker.run_once(now=NOW + timedelta(seconds=30))
        assert second is not None
        assert task_store.get_task(second.task_id).status == "succeeded"
        assert state["n"] == 2
    finally:
        _close_graph(worker, task_store, record_store, event_store, client)


# -- Drill 3: persistent failure -> dead-letter isolation ----------------------


def test_drill3_persistent_failure_dead_letters_and_stops_claiming(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"still broken")

    worker, task_store, record_store, event_store, client = _graph_env(tmp_path, handler)
    try:
        _enqueue_graph(task_store, "broken-1", max_attempts=2)
        worker.run_once(now=NOW)  # attempt 1 -> retry_wait
        task = task_store.get_task("broken-1")
        assert task.status == "retry_wait"
        worker.run_once(now=NOW + timedelta(seconds=30))  # attempt 2 -> dead_letter
        task = task_store.get_task("broken-1")
        assert task.status == "dead_letter"
        assert "RetryableError" in (task.last_error or "")

        # Isolation: a dead-lettered task is never claimed again (no spin).
        assert worker.run_once(now=NOW + timedelta(seconds=3600)) is None
        assert worker.run_until_empty(max_tasks=10, now=NOW + timedelta(seconds=3600)) == []
        assert task_store.count_by_status("dead_letter") == 1
        assert task_store.count_by_status("succeeded") == 0
    finally:
        _close_graph(worker, task_store, record_store, event_store, client)


# -- Drill 4: large-file disconnect, Range resume, lease heartbeat ------------


class _ChunkedTransport:
    """Serves one body; drops the first stream at 50%, then honours Range."""

    def __init__(self, body: bytes, *, chunk_size: int = 1000) -> None:
        self.body = body
        self.chunk_size = chunk_size
        self.calls: list[dict[str, str]] = []

    def fetch(self, url: str, *, headers: dict[str, str], timeout: float = 60.0) -> object:
        self.calls.append(dict(headers))
        start = 0
        match = re.match(r"bytes=(\d+)-", headers.get("Range", ""))
        if match:
            start = int(match.group(1))
        interrupt = len(self.calls) == 1 and start == 0
        return _ChunkedDownload(self.body, start, interrupt, self.chunk_size)


class _ChunkedDownload:
    def __init__(self, body: bytes, start: int, interrupt: bool, chunk_size: int) -> None:
        self._body = body
        self._start = start
        self._interrupt = interrupt
        self._chunk_size = chunk_size
        self.status_code = 206 if start > 0 else 200
        self.headers = {"Content-Length": str(len(body) - start)}

    def iter_chunks(self, chunk_size: int):
        position = self._start
        while position < len(self._body):
            if self._interrupt and position >= len(self._body) // 2:
                raise ConnectionError("simulated mid-stream disconnect")
            yield self._body[position : position + chunk_size]
            position += chunk_size

    def close(self) -> None:
        return None


class _CountingTaskStore:
    """Delegating task store counting ``renew_lease`` calls (heartbeat probe)."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store
        self.renew_count = 0

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def renew_lease(self, task_id: str, lease_owner: str, extend_seconds: int, now=None) -> None:
        self.renew_count += 1
        self._store.renew_lease(task_id, lease_owner, extend_seconds, now=now)


def _media_env(tmp_path: Path, transport, **kwargs):
    task_store = _CountingTaskStore(TaskStore(tmp_path / "tasks.db"))
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    renewals = {"n": 0}

    def _renew() -> None:
        renewals["n"] += 1

    downloader = ResumableDownloader(
        artifact_store, transport=transport, lease_renewer=_renew,
        renew_every_chunks=4, **kwargs,
    )
    worker = MediaWorker(
        task_store=task_store, artifact_store=artifact_store,
        record_store=record_store, event_store=event_store,
        downloader=downloader, lease_owner="fault-media",
    )
    return worker, task_store, artifact_store, record_store, event_store, renewals


def test_drill4_large_file_resume_range_and_lease_heartbeat(tmp_path: Path) -> None:
    body = b"fault-injection-" * 500  # 8 000-byte payload
    expected_sha = hashlib.sha256(body).hexdigest()
    transport = _ChunkedTransport(body)
    worker, task_store, artifact_store, record_store, event_store, renewals = _media_env(
        tmp_path, transport, chunk_size=1000
    )
    try:
        task_store.enqueue(
            Task(
                task_id="big-1", site_id="target_media_pipeline", worker_type="media",
                action="download", target_url="https://fault.test/big.bin",
                params={
                    "url": "https://fault.test/big.bin",
                    "content_type": "application/octet-stream",
                    "expected_size": len(body),
                    "expected_sha256": expected_sha,
                },
                idempotency_key="media:big", priority=80,
                next_run_at=NOW, created_at=NOW, updated_at=NOW,
            ),
            now=NOW,
        )

        # Attempt 1: dies at 50%; the .part file (4000 bytes) survives.
        first = worker.run_once(now=NOW)
        assert first is not None
        task = task_store.get_task("big-1")
        assert task.status == "retry_wait"
        assert renewals["n"] > 0 or task_store.renew_count > 0  # heartbeat fired mid-stream

        # Attempt 2: resumes via Range and never re-fetches the first half.
        second = worker.run_once(now=NOW + timedelta(seconds=31))
        assert second is not None
        task = task_store.get_task("big-1")
        assert task.status == "succeeded"
        assert transport.calls == [{}, {"Range": "bytes=4000-"}]
        payload = next(artifact_store.root.rglob("*.bin"))
        assert payload.read_bytes() == body
        assert hashlib.sha256(payload.read_bytes()).hexdigest() == expected_sha
        assert not list(artifact_store.root.rglob("*.part"))
        assert len(record_store.list_by_site("target_media_pipeline")) == 1
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


# -- Drill 5: disk safety valve + 403/429 circuit breaker ---------------------


def test_drill5_disk_full_valve_stops_media_without_spinning(tmp_path: Path) -> None:
    body = b"x" * 1_000
    transport = _ChunkedTransport(body)
    worker, task_store, artifact_store, record_store, event_store, _ = _media_env(
        tmp_path, transport, min_free_bytes=1_000_000, free_space_fn=lambda _p: 42
    )
    try:
        task_store.enqueue(
            Task(
                task_id="disk-1", site_id="target_media_pipeline", worker_type="media",
                action="download", target_url="https://fault.test/full.bin",
                params={"url": "https://fault.test/full.bin"},
                idempotency_key="media:disk", priority=80,
                next_run_at=NOW, created_at=NOW, updated_at=NOW,
            ),
            now=NOW,
        )
        processed = worker.run_once(now=NOW)
        assert processed is not None
        task = task_store.get_task("disk-1")
        assert task.status == "dead_letter"  # graceful, non-retryable stop
        assert "InsufficientDiskSpaceError" in (task.last_error or "")
        assert "insufficient disk space" in (task.last_error or "").lower()
        # Fast stop-loss: nothing left to claim, no loop, no partial artifact.
        assert worker.run_once(now=NOW + timedelta(seconds=3600)) is None
        assert not list(artifact_store.root.rglob("*.part"))
        assert task_store.count_by_status("dead_letter") == 1
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_drill5_repeated_403_trips_breaker_and_fast_fails() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(403, content=b"forbidden")

    client = HTTPClient(
        transport=httpx.MockTransport(handler),
        retry={"max_attempts": 1},
        breaker={"threshold": 3, "cooldown_seconds": 60.0},
    )
    try:
        with pytest.raises(NonRetryableError):
            client.get("https://breaker.test/a")
        with pytest.raises(NonRetryableError):
            client.get("https://breaker.test/b")
        assert client.breaker_state.value != "open"  # 2 failures < threshold 3
        with pytest.raises(NonRetryableError):
            client.get("https://breaker.test/c")
        assert client.breaker_state.value == "open"  # tripped on the 3rd 403

        # Fast-fail: rejected before any network call, no retry storm.
        with pytest.raises(CircuitOpenError):
            client.get("https://breaker.test/d")
        with pytest.raises(CircuitOpenError):
            client.get("https://breaker.test/e")
        assert calls["n"] == 3  # the open breaker never reached the transport
    finally:
        client.close()
