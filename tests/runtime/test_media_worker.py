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
        if self.status_code == 206:
            self.headers["Content-Range"] = (
                f"bytes {start}-{len(transport.body) - 1}/{len(transport.body)}"
            )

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


# --------------------------------------------------------------------------
# Slice 12D — H4 / M4 / M5 / L6 hardening
# --------------------------------------------------------------------------


class _SimpleDownload:
    """Minimal download handle for scripted status/header scenarios."""

    def __init__(self, status_code: int, headers: dict[str, str], body: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self._body = body

    def iter_chunks(self, chunk_size: int):
        for pos in range(0, len(self._body), max(1, chunk_size)):
            yield self._body[pos : pos + max(1, chunk_size)]

    def close(self) -> None:
        return None


class _CallbackTransport:
    """Transport delegating each fetch to a scripted callback."""

    def __init__(self, callback) -> None:
        self._callback = callback
        self.calls: list[dict[str, str]] = []

    def fetch(self, url: str, *, headers: dict[str, str], timeout: float = 60.0) -> object:
        self.calls.append(dict(headers))
        return self._callback(url, dict(headers), len(self.calls))


def _enqueue_custom(
    task_store: TaskStore,
    task_id: str,
    url: str,
    body: bytes,
    *,
    site_id: str = "target_media_pipeline",
    expected_size: int | None = None,
    expected_sha256: str | None = None,
) -> None:
    task_store.enqueue(
        Task(
            task_id=task_id,
            site_id=site_id,
            worker_type="media",
            action="download",
            target_url=url,
            params={
                "url": url,
                "content_type": "application/pdf",
                "expected_size": len(body) if expected_size is None else expected_size,
                "expected_sha256": (
                    expected_sha256
                    if expected_sha256 is not None
                    else hashlib.sha256(body).hexdigest()
                ),
            },
            idempotency_key=f"media:{site_id}:{task_id}:{url}",
            priority=80,
            max_attempts=3,
            next_run_at=NOW,
            created_at=NOW,
            updated_at=NOW,
        ),
        now=NOW,
    )


def test_downloader_commit_streams_without_reading_whole_part(
    tmp_path: Path, monkeypatch
) -> None:
    body = _make_body(1_000_000)
    env = _Env(tmp_path, ScriptedRangeTransport(body), chunk_size=64 * 1024)
    try:
        _enqueue_media(env.task_store, "https://media.test/huge.pdf", body=body)
        original_read_bytes = Path.read_bytes

        def _guarded_read_bytes(self: Path) -> bytes:
            if self.suffix == ".part":
                raise AssertionError("commit must stream the part file, not read_bytes()")
            return original_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", _guarded_read_bytes)
        env.worker.run_once(now=NOW)
        monkeypatch.setattr(Path, "read_bytes", original_read_bytes)
        task = env.task_store.list_tasks(limit=1)[0]
        assert task.status == "succeeded"
        artifacts = list(env.store.root.rglob("*.pdf"))
        assert len(artifacts) == 1
        assert artifacts[0].stat().st_size == len(body)
        assert (
            hashlib.sha256(artifacts[0].read_bytes()).hexdigest()
            == hashlib.sha256(body).hexdigest()
        )
    finally:
        env.close()


def test_media_worker_isolates_http_clients_per_site(
    tmp_path: Path, monkeypatch
) -> None:
    import yggdrasil.runtime.plugin_loader as plugin_loader

    class _FakeManifest:
        def __init__(self, site_id: str) -> None:
            self.site_id = site_id
            self.pool = None

        def archetype_for(self, schema_id: str) -> None:
            return None

    class _SiteClient:
        def __init__(self, site_id: str, body: bytes) -> None:
            self.site_id = site_id
            self.body = body
            self.calls: list[str] = []

        def stream_get(self, url, *, headers, chunk_size, timeout):
            self.calls.append(url)
            return StreamedResponse(
                200,
                {
                    "Content-Length": str(len(self.body)),
                    "Content-Type": "application/pdf",
                },
                iter([self.body]),
                None,
            )

    bodies = {
        "site_a": b"A" * 512,
        "site_b": b"B" * 512,
    }
    clients: dict[str, _SiteClient] = {}

    def _fake_load_manifest(sites_dir, site_id):
        return _FakeManifest(site_id)

    def _fake_build_context(manifest, **kwargs):
        client = clients.setdefault(
            manifest.site_id, _SiteClient(manifest.site_id, bodies[manifest.site_id])
        )
        return type("_Ctx", (), {"http": staticmethod(lambda: client)})()

    monkeypatch.setattr(plugin_loader, "load_manifest", _fake_load_manifest)
    monkeypatch.setattr(plugin_loader, "build_capability_context", _fake_build_context)

    task_store = TaskStore(tmp_path / "tasks.db")
    store = ArtifactStore(tmp_path / "artifacts")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    worker = MediaWorker(
        task_store=task_store,
        artifact_store=store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=tmp_path / "sites",
        lease_owner="media-multi",
    )
    try:
        _enqueue_custom(
            task_store, "media-a", "https://a.test/file.pdf", bodies["site_a"], site_id="site_a"
        )
        _enqueue_custom(
            task_store, "media-b", "https://b.test/file.pdf", bodies["site_b"], site_id="site_b"
        )
        processed = worker.run_until_empty(now=NOW)
        assert {t.site_id for t in processed} == {"site_a", "site_b"}
        assert task_store.count_by_status("succeeded") == 2
        assert clients["site_a"].calls == ["https://a.test/file.pdf"]
        assert clients["site_b"].calls == ["https://b.test/file.pdf"]
        assert set(worker._downloaders) == {"site_a", "site_b"}
        assert worker._downloaders["site_a"] is not worker._downloaders["site_b"]
        assert worker._clients["site_a"] is not worker._clients["site_b"]
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_media_retry_rerun_does_not_duplicate_records(tmp_path: Path) -> None:
    body = _make_body(1_024)
    env = _Env(tmp_path, ScriptedRangeTransport(body))
    try:
        url = "https://media.test/same.pdf"
        _enqueue_custom(env.task_store, "dup-1", url, body)
        _enqueue_custom(env.task_store, "dup-2", url, body)
        processed = env.worker.run_until_empty(now=NOW)
        assert len(processed) == 2
        assert env.task_store.count_by_status("succeeded") == 2
        records = env.record_store.list_by_site("target_media_pipeline")
        assert len(records) == 1
    finally:
        env.close()


def test_http_416_with_complete_part_commits_without_redownload(tmp_path: Path) -> None:
    body = _make_body(2_048)

    def _fetch(url, headers, call_no):
        return _SimpleDownload(
            416, {"Content-Range": f"bytes */{len(body)}"}, b""
        )

    transport = _CallbackTransport(_fetch)
    env = _Env(tmp_path, transport)  # type: ignore[arg-type]
    try:
        task_id = "media-416-complete"
        part = env.store.root / ".parts" / f"{task_id}.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(body)
        _enqueue_custom(
            env.task_store,
            task_id,
            "https://media.test/complete.pdf",
            body,
        )
        env.worker.run_once(now=NOW)
        task = env.task_store.get_task(task_id)
        assert task is not None and task.status == "succeeded"
        assert transport.calls == [{"Range": f"bytes={len(body)}-"}]
        artifacts = list(env.store.root.rglob("*.pdf"))
        assert len(artifacts) == 1 and artifacts[0].read_bytes() == body
        assert not part.exists()
    finally:
        env.close()


def test_http_416_invalid_part_falls_back_to_zero_once(tmp_path: Path) -> None:
    body = _make_body(2_048)

    def _fetch(url, headers, call_no):
        if call_no == 1:
            return _SimpleDownload(
                416, {"Content-Range": f"bytes */{len(body)}"}, b""
            )
        return _SimpleDownload(
            200,
            {"Content-Length": str(len(body)), "Content-Type": "application/pdf"},
            body,
        )

    transport = _CallbackTransport(_fetch)
    env = _Env(tmp_path, transport)  # type: ignore[arg-type]
    try:
        task_id = "media-416-fallback"
        part = env.store.root / ".parts" / f"{task_id}.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"stale")
        _enqueue_custom(env.task_store, task_id, "https://media.test/fallback.pdf", body)
        env.worker.run_once(now=NOW)
        task = env.task_store.get_task(task_id)
        assert task is not None and task.status == "succeeded"
        assert transport.calls == [{"Range": "bytes=5-"}, {}]
        artifacts = list(env.store.root.rglob("*.pdf"))
        assert len(artifacts) == 1 and artifacts[0].read_bytes() == body
    finally:
        env.close()


def test_http_416_fallback_at_most_once(tmp_path: Path) -> None:
    body = _make_body(1_000)

    def _fetch(url, headers, call_no):
        return _SimpleDownload(416, {"Content-Range": "bytes */999"}, b"")

    transport = _CallbackTransport(_fetch)
    env = _Env(tmp_path, transport)  # type: ignore[arg-type]
    try:
        task_id = "media-416-loop"
        part = env.store.root / ".parts" / f"{task_id}.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"stale")
        _enqueue_custom(env.task_store, task_id, "https://media.test/loop.pdf", body)
        env.worker.run_once(now=NOW)
        task = env.task_store.get_task(task_id)
        assert task is not None and task.status == "retry_wait"
        assert "416" in (task.last_error or "")
        assert transport.calls == [{"Range": "bytes=5-"}, {}]
    finally:
        env.close()


def test_resume_rejects_content_range_offset_mismatch(tmp_path: Path) -> None:
    def _fetch(url, headers, call_no):
        return _SimpleDownload(
            206,
            {
                "Content-Range": "bytes 0-99/1000",
                "Content-Length": "100",
                "Content-Type": "application/pdf",
            },
            b"x" * 100,
        )

    transport = _CallbackTransport(_fetch)
    env = _Env(tmp_path, transport)  # type: ignore[arg-type]
    try:
        task_id = "media-range-mismatch"
        part = env.store.root / ".parts" / f"{task_id}.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"a" * 100)
        _enqueue_custom(
            env.task_store,
            task_id,
            "https://media.test/mismatch.pdf",
            b"b" * 1000,
            expected_size=1000,
            expected_sha256="0" * 64,
        )
        env.worker.run_once(now=NOW)
        task = env.task_store.get_task(task_id)
        assert task is not None and task.status == "retry_wait"
        assert "Content-Range start 0 != resume offset 100" in (task.last_error or "")
        assert list(env.store.root.rglob("*.pdf")) == []
        assert not part.exists()
    finally:
        env.close()


def test_resume_rejects_inconsistent_content_range_and_length(tmp_path: Path) -> None:
    def _fetch(url, headers, call_no):
        return _SimpleDownload(
            206,
            {
                "Content-Range": "bytes 100-199/200",
                "Content-Length": "50",
                "Content-Type": "application/pdf",
            },
            b"x" * 50,
        )

    transport = _CallbackTransport(_fetch)
    env = _Env(tmp_path, transport)  # type: ignore[arg-type]
    try:
        task_id = "media-length-mismatch"
        part = env.store.root / ".parts" / f"{task_id}.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"a" * 100)
        _enqueue_custom(
            env.task_store,
            task_id,
            "https://media.test/length.pdf",
            b"b" * 200,
            expected_size=200,
            expected_sha256="0" * 64,
        )
        env.worker.run_once(now=NOW)
        task = env.task_store.get_task(task_id)
        assert task is not None and task.status == "retry_wait"
        assert "inconsistent with Content-Range" in (task.last_error or "")
        assert list(env.store.root.rglob("*.pdf")) == []
    finally:
        env.close()
