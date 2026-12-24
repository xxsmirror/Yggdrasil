"""Offline end-to-end test: graph workshop dispatches, media workshop downloads.

Target D exercises the cross-workshop pipeline with zero network: the graph
worker (full mode) parses the detail page and enqueues ``worker_type="media"``
tasks; the media worker then streams each file with Range resume — the first
file is interrupted at 50% and only completes on the second attempt. All
timing is driven by an explicit UTC ``now`` (no ``time.sleep``).
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.runtime.workers.media import MediaWorker, ResumableDownloader
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

SITES = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 1, 1, tzinfo=UTC)
DETAIL = "https://pipeline.test/detail"

FILES = {
    "https://pipeline.test/files/report.pdf": b"P" * 8_000,
    "https://pipeline.test/files/clip.mp4": b"M" * 4_000,
}


def _content_type(url: str) -> str:
    return "video/mp4" if url.endswith(".mp4") else "application/pdf"


def _detail_html() -> str:
    links = []
    for url, body in FILES.items():
        links.append(
            f'<a class="download" href="{url}" data-size="{len(body)}" '
            f'data-sha256="{hashlib.sha256(body).hexdigest()}" '
            f'data-type="{_content_type(url)}">report</a>'
        )
    return "<html><body><h1>Media pipeline</h1>" + "".join(links) + "</body></html>"


class FlakyTransport:
    """Serves the pipeline's files; drops the first file's stream at 50%."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.counts: dict[str, int] = {}

    def fetch(self, url: str, *, headers: dict[str, str], timeout: float = 60.0) -> object:
        self.calls.append((url, dict(headers)))
        self.counts[url] = self.counts.get(url, 0) + 1
        body = FILES[url]
        start = 0
        match = re.match(r"bytes=(\d+)-", headers.get("Range", ""))
        if match:
            start = int(match.group(1))
        # Only the first file is flaky on its FIRST attempt; the second file
        # downloads cleanly, and the first file resumes via Range afterwards.
        interrupt = url.endswith("report.pdf") and self.counts[url] == 1
        return _Download(self, body, start, interrupt)


class _Download:
    def __init__(self, transport: FlakyTransport, body: bytes, start: int, interrupt: bool) -> None:
        self._transport = transport
        self._body = body
        self._start = start
        self._interrupt = interrupt
        self.status_code = 206 if start > 0 else 200
        self.headers = {"Content-Length": str(len(body) - start), "Content-Type": "application/pdf"}

    def iter_chunks(self, chunk_size: int):
        position = self._start
        while position < len(self._body):
            if self._interrupt and position >= len(self._body) // 2:
                raise ConnectionError("simulated mid-stream disconnect")
            yield self._body[position : position + chunk_size]
            position += chunk_size

    def close(self) -> None:
        return None


def test_graph_dispatches_media_and_media_resumes_after_interrupt(tmp_path: Path) -> None:
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == DETAIL:
            return httpx.Response(
                200, content=_detail_html().encode("utf-8"),
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(404, content=b"nope")

    client = HTTPClient(transport=httpx.MockTransport(handler))
    graph = GraphWorker(
        task_store=task_store, artifact_store=artifact_store,
        record_store=record_store, event_store=event_store,
        sites_dir=SITES, http_client=client,
    )
    try:
        task_store.enqueue(
            Task(
                task_id="detail-1", site_id="target_media_pipeline", worker_type="graph",
                action="fetch_detail", target_url=DETAIL, params={},
                idempotency_key="detail:" + DETAIL, priority=50,
                next_run_at=NOW, created_at=NOW, updated_at=NOW,
            ),
            now=NOW,
        )
        processed = graph.run_once(now=NOW)
        assert processed is not None
        # Detail parsed + two media tasks dispatched through the ledger only.
        assert len(record_store.list_by_site("target_media_pipeline")) == 1
        media_tasks = task_store.list_tasks(worker_type="media")
        assert len(media_tasks) == 2

        transport = FlakyTransport()
        # chunk 1000 => the interrupt lands exactly at half of the 8000-byte file.
        downloader = ResumableDownloader(artifact_store, transport=transport, chunk_size=1000)
        media = MediaWorker(
            task_store=task_store, artifact_store=artifact_store,
            record_store=record_store, event_store=event_store,
            downloader=downloader, lease_owner="media-d",
        )

        # First media claim dies at 50% of the first file -> retry_wait.
        first = media.run_once(now=NOW)
        assert first is not None
        assert task_store.get_task(first.task_id).status == "retry_wait"

        # Resume at T+31s: the interrupted file continues via Range (the first
        # half is never re-downloaded) and the second file downloads cleanly.
        rest = media.run_until_empty(max_tasks=10, now=NOW + timedelta(seconds=31))
        assert len(rest) == 2
        assert task_store.count_by_status("succeeded") == 3  # detail + 2 media files

        pdf_calls = [c for c in transport.calls if c[0] == "https://pipeline.test/files/report.pdf"]
        assert len(pdf_calls) == 2  # interrupted once, resumed once
        assert pdf_calls[1][1] == {"Range": "bytes=4000-"}
        mp4_calls = [c for c in transport.calls if c[0] == "https://pipeline.test/files/clip.mp4"]
        assert len(mp4_calls) == 1  # downloaded cleanly, no Range needed
        assert mp4_calls[0][1] == {}
        assert len(list(artifact_store.root.rglob("*.pdf"))) == 1
        assert len(list(artifact_store.root.rglob("*.mp4"))) == 1
        assert not list(artifact_store.root.rglob("*.part"))
        pdf = next(artifact_store.root.rglob("*.pdf")).read_bytes()
        mp4 = next(artifact_store.root.rglob("*.mp4")).read_bytes()
        assert hashlib.sha256(pdf).hexdigest() == hashlib.sha256(FILES["https://pipeline.test/files/report.pdf"]).hexdigest()
        assert hashlib.sha256(mp4).hexdigest() == hashlib.sha256(FILES["https://pipeline.test/files/clip.mp4"]).hexdigest()
        assert len(record_store.list_by_site("target_media_pipeline")) == 3  # detail + 2 files
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()
