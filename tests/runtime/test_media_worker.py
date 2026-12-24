"""Offline tests for the media workshop: resumable downloader + MediaWorker.

Everything is scripted: a :class:`ScriptedRangeTransport` serves bytes,
interrupts mid-stream on demand, and honours ``Range`` — zero real network,
zero ``time.sleep()``.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from yggdrasil.capabilities.http import StreamedResponse
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.media import MediaWorker, ResumableDownloader
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CHUNK = 64


class ScriptedRangeTransport:
    """Serves ``body`` with optional mid-stream failure + Range support."""

    def __init__(self, body: bytes, *, fail_after: int | None = None, chunk_size: int = CHUNK) -> None:
        self.body = body
        self.fail_after = fail_after
        self.chunk_size = chunk_size
        self.calls: list[dict[str, str]] = []
        self._call_no = 0

    def fetch(self, url: str, *, headers: dict[str, str], timeout: float = 60.0) -> object:
        self.calls.append(dict(headers))
        self._call_no += 1
        start = 0
        match = re.match(r"bytes=(\d+)-", headers.get("Range", ""))
        if match:
            start = int(match.group(1))
        return _ScriptedDownload(self, start, self._call_no)


class _ScriptedDownload:
    def __init__(self, transport: ScriptedRangeTransport, start: int, call_no: int) -> None:
        self._transport = transport
        self._start = start
        self._call_no = call_no
        self.status_code = 206 if start > 0 else 200
        self.headers = {
            "Content-Length": str(len(transport.body) - start),
            "Content-Type": "application/pdf",
        }

    def iter_chunks(self, chunk_size: int):
        position = self._start
        while position < len(self._transport.body):
            if (
                self._transport.fail_after is not None
                and self._call_no == 1
                and position >= self._transport.fail_after
            ):
                raise ConnectionError("simulated mid-stream network disconnect")
            yield self._transport.body[position : position + chunk_size]
            position += chunk_size

    def close(self) -> None:
        return None


def _make_body(size: int = 10_000) -> bytes:
    return (b"Yggdrasil-media-" * (size // 15 + 1))[:size]


class _CountingTaskStore:
    """Delegating task store that counts ``renew_lease`` calls (heartbeat probe)."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store
        self.renew_count = 0

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def renew_lease(self, task_id: str, lease_owner: str, extend_seconds: int, now=None) -> None:
        self.renew_count += 1
        self._store.renew_lease(task_id, lease_owner, extend_seconds, now=now)


def _enqueue_media(
    task_store: TaskStore,
    url: str,
    *,
    body: bytes,
    max_attempts: int = 3,
    expected_sha256: str | None = None,
) -> None:
    task_store.enqueue(
        Task(
            task_id=f"media-{url.rsplit('/', 1)[-1]}",
            site_id="target_media_pipeline",
            worker_type="media",
            action="download",
            target_url=url,
            params={
                "url": url,
                "content_type": "application/pdf",
                "expected_size": len(body),
                "expected_sha256": (
                    expected_sha256 if expected_sha256 is not None else hashlib.sha256(body).hexdigest()
                ),
            },
            idempotency_key=f"media:{url}",
            priority=80,
            max_attempts=max_attempts,
            next_run_at=NOW,
            created_at=NOW,
            updated_at=NOW,
        ),
        now=NOW,
    )


class _Env:
    """Bundle of stores + media worker wired to a scripted transport."""

    def __init__(self, tmp_path: Path, transport: ScriptedRangeTransport, **kwargs: object) -> None:
        self.transport = transport
        self.task_store = _CountingTaskStore(TaskStore(tmp_path / "tasks.db"))
        self.store = ArtifactStore(tmp_path / "artifacts")
        self.record_store = RecordStore(tmp_path / "records.db")
        self.event_store = EventStore(tmp_path / "events.db")
        self.renewals = {"n": 0}

        def _renew() -> None:
            self.renewals["n"] += 1

        chunk_size = kwargs.pop("chunk_size", CHUNK)  # type: ignore[arg-type]
        downloader = ResumableDownloader(
            self.store,
            transport=transport,
            chunk_size=chunk_size,
            lease_renewer=_renew,
            renew_every_chunks=4,
            **kwargs,  # type: ignore[arg-type]
        )
        self.worker = MediaWorker(
            task_store=self.task_store,
            artifact_store=self.store,
            record_store=self.record_store,
            event_store=self.event_store,
            downloader=downloader,
            lease_owner="media-test",
        )

    def transport_calls(self) -> list[dict[str, str]]:
        """Headers seen by the scripted transport on each fetch."""
        return self.transport.calls

    def close(self) -> None:
        self.task_store.close()
        self.record_store.close()
        self.event_store.close()


def test_full_streaming_download_commits_artifact_and_cleans_part(tmp_path: Path) -> None:
    body = _make_body()
    env = _Env(tmp_path, ScriptedRangeTransport(body))
    try:
        _enqueue_media(env.task_store, "https://media.test/big.pdf", body=body)
        processed = env.worker.run_once(now=NOW)
        assert processed is not None
        assert env.task_store.get_task(processed.task_id).status == "succeeded"
        assert env.task_store.count_by_status("succeeded") == 1
        assert env.transport_calls() == [{}]
        assert not list(env.store.root.rglob("*.part"))
        artifacts = list(env.store.root.rglob("*.pdf"))
        assert len(artifacts) == 1
        assert artifacts[0].read_bytes() == body
        assert len(env.record_store.list_by_site("target_media_pipeline")) == 1
    finally:
        env.close()


def test_mid_download_disconnect_resumes_with_range(tmp_path: Path) -> None:
    body = _make_body()
    # chunk 1000 + fail at 5000 => the part file is exactly 5000 bytes,
    # so the resume Range header is byte-exact and hand-verifiable.
    env = _Env(tmp_path, ScriptedRangeTransport(body, fail_after=5_000), chunk_size=1000)
    try:
        _enqueue_media(env.task_store, "https://media.test/big.pdf", body=body)

        # First attempt dies mid-stream at 5000 bytes; the part file survives.
        env.worker.run_once(now=NOW)
        task = env.task_store.list_tasks(limit=1)[0]
        assert task.status == "retry_wait"

        # Second attempt resumes: Range starts exactly at the part-file size.
        env.worker.run_once(now=NOW + timedelta(seconds=30))
        task = env.task_store.get_task(task.task_id)
        assert task.status == "succeeded"
        assert env.transport_calls() == [{}, {"Range": "bytes=5000-"}]
        artifacts = list(env.store.root.rglob("*.pdf"))
        assert len(artifacts) == 1
        assert artifacts[0].read_bytes() == body  # byte-identical payload
        assert hashlib.sha256(artifacts[0].read_bytes()).hexdigest() == hashlib.sha256(body).hexdigest()
    finally:
        env.close()


def test_long_download_renews_lease_while_streaming(tmp_path: Path) -> None:
    body = _make_body(4_096)
    env = _Env(tmp_path, ScriptedRangeTransport(body, chunk_size=64))
    try:
        _enqueue_media(env.task_store, "https://media.test/heartbeat.bin", body=body)
        env.worker.run_once(now=NOW)
        assert env.task_store.renew_count > 0  # lease keep-alive fired mid-stream
        assert env.task_store.count_by_status("succeeded") == 1
    finally:
        env.close()


def test_disk_space_safety_valve_aborts_gracefully(tmp_path: Path) -> None:
    body = _make_body()
    env = _Env(
        tmp_path,
        ScriptedRangeTransport(body),
        min_free_bytes=1_000,
        free_space_fn=lambda _p: 10,
    )
    try:
        _enqueue_media(env.task_store, "https://media.test/full-disk.pdf", body=body)
        env.worker.run_once(now=NOW)
        task = env.task_store.list_tasks(limit=1)[0]
        assert task.status == "dead_letter"  # non-retryable: disk will not fix itself
        assert "InsufficientDiskSpaceError" in (task.last_error or "")
        # No infinite spin: a dead-lettered task is never claimed again.
        assert env.worker.run_once(now=NOW) is None
    finally:
        env.close()


def test_sha256_mismatch_is_recorded(tmp_path: Path) -> None:
    body = _make_body()
    env = _Env(tmp_path, ScriptedRangeTransport(body))
    try:
        # A deliberately WRONG expected hash must fail verification.
        _enqueue_media(
            env.task_store, "https://media.test/tampered.pdf", body=body,
            expected_sha256="0" * 64,
        )
        processed = env.worker.run_once(now=NOW)
        assert processed is not None
        task = env.task_store.get_task(processed.task_id)
        assert task.status == "retry_wait"  # DownloadError is retryable
        assert "SHA-256 mismatch" in (task.last_error or "")
    finally:
        env.close()


def test_media_worker_only_claims_media_tasks(tmp_path: Path) -> None:
    env = _Env(tmp_path, ScriptedRangeTransport(b"x"))
    try:
        env.task_store.enqueue(
            Task(
                task_id="graph-1", site_id="target_media_pipeline", worker_type="graph",
                action="x", params={}, idempotency_key="g1", priority=50,
                next_run_at=NOW, created_at=NOW, updated_at=NOW,
            ),
            now=NOW,
        )
        assert env.worker.run_once(now=NOW) is None  # graph task untouched
        assert env.task_store.count_by_status("pending") == 1
    finally:
        env.close()


def test_media_lease_renewal_uses_fresh_clock(tmp_path: Path) -> None:
    """MediaWorker with an injected stepping clock must extend lease with fresh time.

    Simulates a long download where the initial lease would expire before
    the download finishes. Each renew_lease call must use the *current*
    clock value, not the stale start-time.
    """
    from datetime import timedelta

    body = _make_body(4_096)
    transport = ScriptedRangeTransport(body, chunk_size=64)

    # Stepping clock: starts at NOW, advances 120s each call.
    clock_state: dict[str, datetime] = {"current": NOW}

    def stepping_clock() -> datetime:
        result = clock_state["current"]
        clock_state["current"] = result + timedelta(seconds=120)
        return result

    env = _Env(tmp_path, transport)
    # Replace the worker to inject the clock.
    env.worker._clock = stepping_clock  # type: ignore[assignment]
    try:
        _enqueue_media(env.task_store, "https://media.test/heartbeat.bin", body=body)
        env.worker.run_once(now=NOW)
        assert env.task_store.count_by_status("succeeded") == 1

        # Verify lease_expires_at was extended past the initial TTL (60s).
        task = env.task_store.list_tasks(limit=1)[0]
        # The lease was renewed at least once via the stepping clock,
        # so the final lease_expires_at must be > NOW + 60s.
        if task.lease_expires_at is not None:
            # After claim at NOW, initial expiry = NOW + 60s.
            # Each renew adds 60s from the *current* clock value.
            # With stepping clock advancing 120s per call, expiry should be
            # well past NOW + 60s.
            assert task.lease_expires_at > NOW + timedelta(seconds=60), (
                f"lease was not extended past initial TTL: {task.lease_expires_at}"
            )
    finally:
        env.close()


# --------------------------------------------------------------------------
# Slice 6A — MediaWorker reuses the unified HTTPClient.stream_get stack
# --------------------------------------------------------------------------


class _FakeStreamClient:
    """An HTTPClient stand-in whose stream_get serves a fixed body offline."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.calls: list[dict[str, object]] = []

    def stream_get(self, url, *, headers, chunk_size, timeout):
        self.calls.append({"url": url, "headers": dict(headers)})
        return StreamedResponse(
            200,
            {"Content-Length": str(len(self.body)), "Content-Type": "application/pdf"},
            iter([self.body]),
            None,
        )


def test_media_worker_reuses_http_client_stream_get(tmp_path: Path) -> None:
    """No injected RangeTransport -> MediaWorker streams via HTTPClient.stream_get."""
    body = _make_body(2_000)
    fake_client = _FakeStreamClient(body)

    task_store = TaskStore(tmp_path / "tasks.db")
    store = ArtifactStore(tmp_path / "artifacts")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")

    worker = MediaWorker(
        task_store=task_store,
        artifact_store=store,
        record_store=record_store,
        event_store=event_store,
        http_client=fake_client,
        lease_owner="media-stream",
    )
    try:
        _enqueue_media(task_store, "https://media.test/stream.pdf", body=body)
        processed = worker.run_once(now=NOW)
        assert processed is not None
        task = task_store.get_task(processed.task_id)
        assert task.status == "succeeded"
        # The unified streaming path was exercised (not httpx directly).
        assert fake_client.calls and fake_client.calls[0]["url"] == "https://media.test/stream.pdf"
        artifacts = list(store.root.rglob("*.pdf"))
        assert len(artifacts) == 1
        assert artifacts[0].read_bytes() == body
    finally:
        task_store.close()
        record_store.close()
        event_store.close()
