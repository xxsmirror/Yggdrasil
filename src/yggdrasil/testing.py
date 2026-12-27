"""Official offline testing toolkit for Yggdrasil site plugins.

Site tests (``sites/<site_id>/tests/*.py``) can import everything from here
without touching ``yggdrasil.runtime.workers.*`` internals:

- :class:`FakeResponse` / :class:`FakeHTTPTransport`: scripted responses that
  work for both normal ``httpx`` requests and ``curl_cffi`` ``impersonate``
  requests (and can serve directly as an ``httpx.Client`` transport).
- :func:`make_test_context`: builds a real capability-gated ``ctx`` wired to a
  fake HTTP transport with no-op sleeping by default.
- :func:`run_watch_once`: runs one real ``WatchWorker`` cycle against a shared
  ``tmp_path`` store, returning produced records, diff count, derived graph
  tasks, and saved raw-snapshot paths.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.plugin import SiteManifest
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import build_capability_context, load_manifest
from yggdrasil.runtime.site_test import resolve_action_target
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

__all__ = [
    "FakeHTTPTransport",
    "FakeResponse",
    "WatchRunResult",
    "make_test_context",
    "run_watch_once",
]

DEFAULT_CHUNK_SIZE = 64 * 1024


class FakeResponse:
    """Minimal response envelope shared by fake ``httpx`` and impersonate calls."""

    def __init__(
        self,
        content: bytes | str | dict[str, Any] | list[Any] = b"",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "",
        content_type: str | None = None,
    ) -> None:
        resp_headers = dict(headers or {})
        if isinstance(content, (dict, list)):
            body = json.dumps(content, ensure_ascii=False).encode("utf-8")
            ctype = content_type or "application/json"
        elif isinstance(content, str):
            body = content.encode("utf-8")
            ctype = content_type or "text/plain; charset=utf-8"
        else:
            body = bytes(content)
            ctype = content_type
        if ctype and not any(k.lower() == "content-type" for k in resp_headers):
            resp_headers["Content-Type"] = ctype
        self.content = body
        self.status_code = int(status_code)
        self.headers = resp_headers
        self.url = url

    @property
    def ok(self) -> bool:
        """True for 2xx status codes."""
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        """Body decoded as UTF-8 (invalid bytes replaced)."""
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Parse the body as JSON."""
        return json.loads(self.content.decode("utf-8"))

    def iter_content(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Any:
        """Yield body chunks (curl_cffi ``stream=True`` interface)."""
        for i in range(0, len(self.content), max(1, chunk_size)):
            yield self.content[i : i + max(1, chunk_size)]

    def iter_bytes(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Any:
        """Alias of ``iter_content`` (httpx streaming interface)."""
        yield from self.iter_content(chunk_size)

    def close(self) -> None:
        """No-op close so streaming callers can release resources."""


class FakeHTTPTransport:
    """Scripted in-memory HTTP transport for both plain and impersonated calls.

    Register responses with ``add(url, body, status_code=..., headers=...)``
    (or ``queue``). Multiple responses for the same URL are consumed FIFO; an
    unmatched URL returns HTTP 404. Every call is recorded in ``calls`` with
    ``method``, ``url``, ``headers``, ``cookies``, ``params``, ``impersonate``,
    ``data`` and ``proxies`` so tests can assert proxy/TLS behaviour.
    """

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self._queues: dict[str, list[FakeResponse]] = {}
        self.calls: list[dict[str, Any]] = []
        for url, spec in (routes or {}).items():
            items = spec if isinstance(spec, list) else [spec]
            for item in items:
                if isinstance(item, FakeResponse):
                    self._queues.setdefault(url, []).append(item)
                else:
                    self.add(url, item)

    @property
    def requests(self) -> list[dict[str, Any]]:
        """Alias of ``calls`` for callers used to other mock transports."""
        return self.calls

    def add(
        self,
        url: str,
        body: bytes | str | dict[str, Any] | list[Any] | FakeResponse = b"",
        *,
        status_code: int = 200,
        status: int | None = None,
        headers: dict[str, str] | None = None,
        content_type: str | None = None,
    ) -> FakeHTTPTransport:
        """Append one response for ``url`` to its FIFO queue; returns ``self``."""
        resp = body if isinstance(body, FakeResponse) else FakeResponse(
            body, status_code=status if status is not None else status_code,
            headers=headers, url=url, content_type=content_type,
        )
        self._queues.setdefault(url, []).append(resp)
        return self

    def queue(
        self,
        url: str,
        body: bytes | str | dict[str, Any] | list[Any] | FakeResponse = b"",
        **kwargs: Any,
    ) -> FakeHTTPTransport:
        """Alias of :meth:`add` (FIFO queueing terminology)."""
        return self.add(url, body, **kwargs)

    def _next(self, url: str) -> FakeResponse:
        for key in (url, url.split("?")[0]):
            q = self._queues.get(key)
            if q:
                resp = q.pop(0)
                resp.url = url
                return resp
        return FakeResponse(status_code=404, content=b"not found", url=url)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        data: Any = None,
        content: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        impersonate: str | None = None,
        stream: bool = False,
        proxies: dict[str, str] | None = None,
        proxy: str | None = None,
        **extra: Any,
    ) -> FakeResponse:
        """Serve a ``curl_cffi``-style request (also used by ``handle_request``)."""
        self.calls.append(
            {
                "method": method.upper(),
                "url": url,
                "headers": dict(headers or {}),
                "cookies": dict(cookies or {}),
                "params": dict(params) if params else params,
                "impersonate": impersonate,
                "data": data if data is not None else content,
                "proxies": proxies,
                "proxy": proxy,
            }
        )
        return self._next(url)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        """Serve a ``curl_cffi``-style GET request."""
        return self.request("GET", url, **kwargs)

    def handle_request(self, request: Any) -> Any:
        """Serve an ``httpx`` transport request so ``FakeHTTPTransport`` can be
        passed directly as ``HTTPClient(transport=fake)``."""
        import httpx

        body = request.read()
        resp = self.request(
            request.method,
            str(request.url),
            headers=dict(request.headers.items()),
            data=body if body else None,
        )
        return httpx.Response(resp.status_code, content=resp.content, headers=resp.headers)


def _make_http_client(
    manifest: SiteManifest,
    fake: FakeHTTPTransport,
    *,
    clock: Any | None = None,
    sleeper: Any | None = None,
    retry: dict[str, Any] | None = None,
) -> HTTPClient:
    return HTTPClient(
        requests_per_minute=manifest.rate_limit.requests_per_minute,
        max_concurrency=manifest.rate_limit.max_concurrency,
        proxy_mode=manifest.proxy_mode,
        transport=fake,
        impersonate_transport=fake,
        clock=clock,
        sleeper=sleeper or (lambda _s: None),
        retry=retry,
    )


def _in_memory_artifact_writer(site_id: str):
    blobs: dict[str, bytes] = {}

    def _write(data: bytes, **kwargs: Any) -> Artifact:
        art_id = kwargs.get("artifact_id") or uuid.uuid4().hex
        content_hash = hashlib.sha256(data).hexdigest()
        ext = (kwargs.get("ext") or "").lstrip(".") or "bin"
        uri = PurePosixPath(site_id, "in-memory", f"{art_id}.{ext}").as_posix()
        blobs[uri] = data
        return Artifact(
            artifact_id=art_id,
            site_id=kwargs.get("site_id") or site_id,
            task_id=kwargs.get("task_id") or "test-task",
            source_url=kwargs.get("source_url"),
            content_type=kwargs.get("content_type") or "application/octet-stream",
            http_status=kwargs.get("http_status"),
            etag=kwargs.get("etag"),
            content_hash=content_hash,
            byte_size=len(data),
            storage_uri=uri,
            fetched_at=kwargs.get("fetched_at") or datetime.now(UTC),
        )

    _write.blobs = blobs  # type: ignore[attr-defined]
    return _write


def make_test_context(
    manifest: SiteManifest | str,
    *,
    sites_dir: str | Path = "sites",
    transport: FakeHTTPTransport | None = None,
    http_client: Any | None = None,
    artifact_writer: Any | None = None,
    browser_backend: Any | None = None,
    clock: Any | None = None,
    sleeper: Any | None = None,
    retry: dict[str, Any] | None = None,
) -> GatedCapabilityContext:
    """Build a real capability-gated ``ctx`` for offline plugin tests.

    ``manifest`` may be a ``SiteManifest`` or a ``site_id`` (loaded from
    ``sites_dir``). Network calls (both ``httpx`` and ``impersonate``) go to
    ``transport`` (a fresh empty ``FakeHTTPTransport`` when omitted); the
    sleeper defaults to a no-op so token-bucket limits never sleep for real.
    Capability gating is preserved: accessing an undeclared capability still
    raises ``CapabilityNotDeclaredError``.
    """
    if not isinstance(manifest, SiteManifest):
        manifest = load_manifest(sites_dir, str(manifest))
    fake = transport or FakeHTTPTransport()
    client = http_client or _make_http_client(
        manifest, fake, clock=clock, sleeper=sleeper, retry=retry
    )
    writer = artifact_writer or _in_memory_artifact_writer(manifest.site_id)
    return build_capability_context(
        manifest,
        artifact_writer=writer,
        http_client=client,
        clock=clock,
        sleeper=sleeper or (lambda _s: None),
        browser_backend=browser_backend,
    )


@dataclass
class WatchRunResult:
    """Result of one :func:`run_watch_once` cycle."""

    task: Task
    records: list[Record]
    all_records: list[Record]
    diff_count: int
    graph_tasks: list[Task]
    artifacts: list[Artifact] = field(default_factory=list)
    artifact_paths: list[Path] = field(default_factory=list)
    http: FakeHTTPTransport | None = None

    @property
    def succeeded(self) -> bool:
        """True when the claimed task finished with ``status='succeeded'``."""
        return self.task.status == "succeeded"


def run_watch_once(
    site_id: str,
    *,
    tmp_path: str | Path,
    sites_dir: str | Path = "sites",
    action: str | None = None,
    target_url: str | None = None,
    params: dict[str, Any] | None = None,
    task: Task | None = None,
    transport: FakeHTTPTransport | None = None,
    http_client: Any | None = None,
    clock: Any | None = None,
    now: datetime | None = None,
) -> WatchRunResult:
    """Run one real ``WatchWorker`` task offline and report its diff outcome.

    Reusing the same ``tmp_path`` across calls preserves the ``RecordStore``
    diff history (and closes every SQLite connection before returning). Pass a
    shared ``transport`` so each round can queue different responses.

    Returns ``records`` written for THIS task, ``all_records`` currently in the
    store, ``diff_count`` (new ``diff_detected`` events in this run),
    ``graph_tasks`` (new derived graph tasks in this run), and ``artifact_paths``
    (absolute paths of raw snapshots saved on disk).
    """
    manifest = load_manifest(sites_dir, site_id)
    resolved_action, resolved_url, resolved_params, _ = resolve_action_target(
        manifest, action=action, target_url=target_url, params=params
    )
    fake = transport if transport is not None else (None if http_client is not None else FakeHTTPTransport())
    client = http_client or _make_http_client(manifest, fake, clock=clock)  # type: ignore[arg-type]
    owns_client = http_client is None

    root = Path(tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    ts = now or (task.next_run_at if task is not None else datetime.now(UTC))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)

    if task is None:
        task = Task(
            task_id=uuid.uuid4().hex,
            site_id=site_id,
            worker_type="watch",
            action=resolved_action,
            target_url=resolved_url,
            params=resolved_params,
            idempotency_key=f"test-watch:{site_id}:{uuid.uuid4().hex}",
            priority=10,
            status="pending",
            attempt=0,
            max_attempts=3,
            next_run_at=ts,
            created_at=ts,
            updated_at=ts,
        )

    task_store = TaskStore(root / "tasks.db")
    record_store = RecordStore(root / "records.db")
    event_store = EventStore(root / "events.db")
    artifact_store = ArtifactStore(root / "artifacts")
    try:
        task_store.enqueue(task, now=ts)
        prev_diffs = len(event_store.query(event_type="diff_detected", site_id=site_id, limit=10**9))
        prev_graph_ids = {
            t.task_id for t in task_store.list_tasks(worker_type="graph", limit=10**9)
        }
        worker = WatchWorker(
            task_store=task_store,
            artifact_store=artifact_store,
            record_store=record_store,
            event_store=event_store,
            sites_dir=sites_dir,
            http_client=client,
            clock=clock,
            sleeper=lambda _s: None,
        )
        worker.run_once(now=ts)
        stored = task_store.get_task(task.task_id) or task
        all_records = record_store.list_by_site(site_id, limit=10**9)
        produced = [r for r in all_records if r.task_id == task.task_id]
        after_diffs = len(event_store.query(event_type="diff_detected", site_id=site_id, limit=10**9))
        graph_tasks = [
            t for t in task_store.list_tasks(worker_type="graph", limit=10**9)
            if t.task_id not in prev_graph_ids
        ]
        arts = list(worker.last_artifacts)
        art_paths: list[Path] = []
        for art in arts:
            candidate = artifact_store.root.joinpath(*PurePosixPath(art.storage_uri).parts)
            if candidate.is_file():
                art_paths.append(candidate.resolve())
        return WatchRunResult(
            task=stored,
            records=produced,
            all_records=all_records,
            diff_count=max(0, after_diffs - prev_diffs),
            graph_tasks=graph_tasks,
            artifacts=arts,
            artifact_paths=art_paths,
            http=fake if isinstance(fake, FakeHTTPTransport) else None,
        )
    finally:
        task_store.close()
        record_store.close()
        event_store.close()
        if owns_client and hasattr(client, "close"):
            client.close()
