"""Resumable (HTTP Range) streaming downloader for the media workshop.

Design goals (Slice 4):

* **Streaming**: the body arrives in chunks and is written straight to a
  temporary ``<artifact_id>.part`` file — the full payload is never buffered
  in memory by the network path.
* **Crash-safe resume**: a failed attempt leaves the ``.part`` file behind;
  the next attempt detects its size and re-issues
  ``Range: bytes=<offset>-`` so already-downloaded bytes are never re-fetched.
* **Verification before commit**: byte count (``Content-Length`` / expected
  size) and SHA-256 are checked *before* the artifact is committed through
  :class:`~yggdrasil.storage.artifact_store.ArtifactStore`; the ``.part`` file
  is removed only after a successful commit.
* **Engineering safety valves**: lease renewal during long chunked downloads
  (anti-zombie), an injectable disk-space probe with a safety threshold
  (graceful failure instead of a half-written disk), and optional
  max-file-size enforcement.
* **Offline-testable**: the transport is a tiny ``RangeTransport`` protocol —
  tests inject a mock that simulates mid-stream disconnects and Range
  honouring without any network. The default transport lazily imports
  ``httpx`` (never at module import time).

This module lives inside ``runtime.workers.media`` and MUST NOT import the
watch or graph workers (worker isolation, enforced by the AST audit).
"""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from yggdrasil.capabilities.proxy import httpx_proxy_mounts, proxy_mounts
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.errors import YggdrasilError
from yggdrasil.storage.artifact_store import PARTS_DIR_NAME, ArtifactStore

# Suffix for the in-progress temporary file (crash-safe resume anchor).
PART_SUFFIX = ".part"
# Directory (inside the ArtifactStore root) holding temporary part files.
PART_DIR_NAME = PARTS_DIR_NAME

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_UNSATISFIED_RANGE_RE = re.compile(r"bytes\s+\*/(\d+)", re.IGNORECASE)


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value)
    return None
# Default streaming chunk size (64 KiB).
DEFAULT_CHUNK_SIZE = 64 * 1024
# Default disk head-room required below which downloads abort (256 MiB).
DEFAULT_MIN_FREE_BYTES = 256 * 1024 * 1024


class DownloadError(YggdrasilError):
    """A download failed in a way the caller should see (bad status, short body...)."""


class InsufficientDiskSpaceError(YggdrasilError):
    """Disk head-room dropped below the safety threshold — abort gracefully."""


@runtime_checkable
class RangeDownload(Protocol):
    """A streaming HTTP response supporting ranged, chunked iteration."""

    status_code: int
    headers: Mapping[str, str]

    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]: ...  # pragma: no cover
    def close(self) -> None: ...  # pragma: no cover


@runtime_checkable
class RangeTransport(Protocol):
    """Fetches a URL with caller-supplied headers, returning a stream.

    Implementations (real httpx or a test mock) MUST honour the
    ``Range`` header when present and expose the final status code.
    """

    def fetch(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout: float,
    ) -> RangeDownload: ...  # pragma: no cover


class HttpxRangeTransport:
    """Default transport backed by ``httpx`` (imported lazily, never at import time).

    A transport (e.g. ``httpx.MockTransport``) can be injected so tests run
    fully offline; when omitted a real client is built on first use.
    """

    def __init__(self, transport: Any | None = None, *, timeout: float = 60.0) -> None:
        self._transport = transport
        self._timeout = timeout
        self._client: Any = None

    def _build_client(self) -> Any:
        import httpx

        mounts = httpx_proxy_mounts(proxy_mounts()) if self._transport is None else None
        return httpx.Client(
            transport=self._transport,
            timeout=self._timeout,
            mounts=mounts,
        )

    def fetch(self, url: str, *, headers: Mapping[str, str], timeout: float) -> RangeDownload:
        """Send a ranged GET and return a streaming response wrapper."""
        if self._client is None:
            self._client = self._build_client()
        request = _build_request(self._client, url, headers)
        response = self._client.send(request, stream=True)
        return _HttpxRangeDownload(response)


def _build_request(client: Any, url: str, headers: Mapping[str, str]) -> Any:
    """Build a GET request carrying the (possibly ranged) headers."""
    import httpx

    return httpx.Request("GET", url, headers=dict(headers))


class _HttpxRangeDownload:
    """Adapter exposing an ``httpx`` streaming response as a RangeDownload."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self.status_code = int(response.status_code)
        self.headers = dict(response.headers or {})

    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]:
        yield from self._response.iter_bytes(chunk_size)

    def close(self) -> None:
        try:
            self._response.close()
        except Exception:  # noqa: BLE001, S110 - closing an already-dead stream is a no-op
            pass


class ResumableDownloader:
    """Streams a URL to a ``.part`` file with Range resume + verification.

    Parameters
    ----------
    artifact_store:
        Destination store; the ``.part`` file lives under its root in a
        ``.parts`` directory and the final artifact is committed through
        :meth:`ArtifactStore.save`.
    transport:
        Anything implementing :class:`RangeTransport` (the default lazily
        builds an ``httpx`` client; tests inject a mock).
    free_space_fn:
        Injectable ``Callable[[Path], int]`` returning free bytes for a path
        (defaults to :func:`shutil.disk_usage`). Drives the disk safety valve.
    min_free_bytes:
        Head-room that must stay available throughout the download.
    max_file_bytes:
        Optional absolute cap; downloads exceeding it fail fast.
    chunk_size:
        Streaming write granularity.
    lease_renewer:
        Optional zero-arg callback invoked periodically *during* the chunked
        download so long transfers keep their lease alive (anti-zombie).
    renew_every_chunks:
        How many chunks to process between lease renewals / disk checks.
    """

    def __init__(
        self,
        artifact_store: ArtifactStore,
        *,
        transport: RangeTransport | None = None,
        free_space_fn: Callable[[Path], int] | None = None,
        min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
        max_file_bytes: int | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        lease_renewer: Callable[[], None] | None = None,
        renew_every_chunks: int = 64,
    ) -> None:
        self._store = artifact_store
        self._transport = transport or HttpxRangeTransport()
        self._free_space_fn = free_space_fn or _default_free_space
        self._min_free_bytes = max(0, min_free_bytes)
        self._max_file_bytes = max_file_bytes
        self._chunk_size = max(1, chunk_size)
        self._lease_renewer = lease_renewer
        self._renew_every_chunks = max(1, renew_every_chunks)

    def download(
        self,
        *,
        url: str,
        site_id: str,
        task_id: str,
        artifact_id: str,
        content_type: str = "application/octet-stream",
        source_url: str | None = None,
        http_status: int | None = None,
        etag: str | None = None,
        expected_size: int | None = None,
        expected_sha256: str | None = None,
        now: datetime | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        lease_renewer: Callable[[], None] | None = None,
    ) -> Artifact:
        """Download ``url`` resumably and return the committed :class:`Artifact`.

        Raises :class:`InsufficientDiskSpaceError` when head-room runs out,
        :class:`DownloadError` for bad statuses / short bodies / hash mismatch.
        On any failure the ``.part`` file is preserved so the next attempt
        resumes instead of restarting (except for a proven-invalid resume part,
        which is safely discarded before a single clean retry from byte 0).
        ``lease_renewer`` overrides the constructor's renewer for this single
        call (the worker injects a per-task closure here).
        """
        if lease_renewer is not None:
            renewer = lease_renewer
        else:
            renewer = self._lease_renewer
        # The part file is keyed by TASK (stable across attempts) so a retry can
        # always find the bytes already downloaded — the per-attempt artifact_id
        # is only known after the final commit.
        part_path = self._part_path(task_id, artifact_id)
        part_dir = part_path.parent
        part_dir.mkdir(parents=True, exist_ok=True)

        self._check_disk(part_dir, expected=expected_size)

        existing = part_path.stat().st_size if part_path.exists() else 0
        if existing > 0 and self._max_file_bytes is not None and existing > self._max_file_bytes:
            raise DownloadError(
                f"partial file already exceeds max_file_bytes={self._max_file_bytes} for {url}"
            )

        digest: str | None = None
        total = 0
        fallback_allowed = True

        while True:
            existing = part_path.stat().st_size if part_path.exists() else 0
            headers = {"Range": f"bytes={existing}-"} if existing else {}
            download = self._transport.fetch(url, headers=headers, timeout=60.0)
            try:
                status = int(download.status_code)
                if status == 416:
                    if existing > 0 and fallback_allowed:
                        fallback_allowed = False
                        remote_total = self._unsatisfied_total(download.headers)
                        if (
                            remote_total is not None
                            and remote_total == existing
                            and (expected_size is None or expected_size == existing)
                        ):
                            candidate = self._hash_file(part_path, self._chunk_size)
                            if expected_sha256 is None or candidate == expected_sha256:
                                digest = candidate
                                total = existing
                                break
                        # Stale/invalid part: discard it and retry once from byte 0.
                        part_path.unlink(missing_ok=True)
                        continue
                    raise DownloadError(
                        f"HTTP 416 Range Not Satisfiable for {url} (existing={existing})"
                    )
                if status not in (200, 206):
                    raise DownloadError(f"unexpected status {status} for {url}")
                if existing > 0 and status == 200:
                    existing = 0  # server ignored Range — restart from scratch

                expected_total: int | None = None
                if status == 206:
                    content_range = self._content_range(download.headers)
                    if content_range is not None:
                        start, end, cr_total = content_range
                        if start != existing:
                            part_path.unlink(missing_ok=True)
                            raise DownloadError(
                                f"Content-Range start {start} != resume offset "
                                f"{existing} for {url}"
                            )
                        if end < start:
                            raise DownloadError(
                                f"invalid Content-Range end {end} < start {start} for {url}"
                            )
                        if cr_total is not None:
                            expected_total = cr_total
                    elif existing > 0:
                        content_length_hint = self._content_length(download.headers)
                        if content_length_hint is None and expected_size is None:
                            part_path.unlink(missing_ok=True)
                            raise DownloadError(
                                f"206 response without Content-Range/Content-Length "
                                f"on resume for {url}"
                            )

                content_length = self._content_length(download.headers)
                if status == 206:
                    content_range = self._content_range(download.headers)
                    if content_range is not None and content_length is not None:
                        start, end, _ = content_range
                        if content_length != end - start + 1:
                            raise DownloadError(
                                f"Content-Length {content_length} inconsistent with "
                                f"Content-Range {start}-{end} for {url}"
                            )
                    if content_length is not None:
                        if existing > 0:
                            candidate_total = existing + content_length
                            if expected_total is not None and candidate_total != expected_total:
                                raise DownloadError(
                                    f"Content-Length {content_length} inconsistent with "
                                    f"Content-Range total {expected_total} for {url}"
                                )
                            expected_total = candidate_total
                        elif expected_total is None:
                            expected_total = content_length
                elif status == 200 and content_length is not None:
                    expected_total = content_length

                hasher = hashlib.sha256()
                if existing:
                    # Seed the hasher with the bytes already on disk so the final
                    # digest covers the WHOLE file, not just the resumed tail.
                    with part_path.open("rb") as seed_file:
                        while True:
                            block = seed_file.read(self._chunk_size)
                            if not block:
                                break
                            hasher.update(block)
                total = existing
                processed_since_renew = 0
                processed_since_check = 0
                mode = "ab" if existing else "wb"
                with part_path.open(mode, buffering=0) as part_file:
                    for chunk in download.iter_chunks(self._chunk_size):
                        if (
                            self._max_file_bytes is not None
                            and total + len(chunk) > self._max_file_bytes
                        ):
                            raise DownloadError(
                                f"download exceeds max_file_bytes={self._max_file_bytes} for {url}"
                            )
                        part_file.write(chunk)
                        hasher.update(chunk)
                        total += len(chunk)
                        processed_since_renew += 1
                        processed_since_check += 1
                        if on_progress is not None:
                            on_progress(total, expected_total or 0)
                        if processed_since_renew >= self._renew_every_chunks:
                            processed_since_renew = 0
                            if renewer is not None:
                                renewer()
                        if processed_since_check >= self._renew_every_chunks:
                            processed_since_check = 0
                            self._check_disk(part_dir, expected=expected_size or total)

                if expected_size is not None and total != expected_size:
                    part_path.unlink()
                    raise DownloadError(
                        f"size mismatch for {url}: expected {expected_size}, got {total}"
                    )
                if expected_total is not None and total != expected_total:
                    part_path.unlink()
                    raise DownloadError(
                        f"Content-Length/Content-Range total {expected_total} != "
                        f"downloaded {total} for {url}"
                    )
                digest = hasher.hexdigest()
                if expected_sha256 is not None and digest != expected_sha256:
                    part_path.unlink()
                    raise DownloadError(f"SHA-256 mismatch for {url}: expected {expected_sha256}")
                break
            finally:
                download.close()

        assert digest is not None
        fetched_at = _utc(now)
        try:
            artifact = self._store.save_from_path(
                part_path,
                artifact_id=artifact_id,
                site_id=site_id,
                task_id=task_id,
                content_type=content_type,
                source_url=source_url,
                http_status=http_status,
                etag=etag,
                fetched_at=fetched_at,
                move=True,
                expected_sha256=digest,
                expected_size=total,
            )
        finally:
            part_path.unlink(missing_ok=True)
        return artifact

    # -- internals --------------------------------------------------------------

    def _part_path(self, task_id: str, artifact_id: str) -> Path:
        """Location of the crash-safe part file (keyed by task, not artifact)."""
        return self._store.root / PART_DIR_NAME / f"{task_id}{PART_SUFFIX}"

    def _check_disk(self, path: Path, *, expected: int | None) -> None:
        """Fail fast when free disk space drops below the safety threshold."""
        free = int(self._free_space_fn(path))
        required = self._min_free_bytes + (expected or 0)
        if free < required:
            raise InsufficientDiskSpaceError(
                f"insufficient disk space for {path}: {free} free, "
                f"need at least {required} (threshold {self._min_free_bytes})"
            )

    @staticmethod
    def _content_length(headers: Mapping[str, str]) -> int | None:
        raw = _header_value(headers, "content-length")
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    @staticmethod
    def _content_range(headers: Mapping[str, str]) -> tuple[int, int, int | None] | None:
        raw = _header_value(headers, "content-range")
        if raw is None:
            return None
        match = _CONTENT_RANGE_RE.match(raw.strip())
        if match is None:
            return None
        start = int(match.group(1))
        end = int(match.group(2))
        total_raw = match.group(3)
        total = None if total_raw == "*" else int(total_raw)
        return start, end, total

    @staticmethod
    def _unsatisfied_total(headers: Mapping[str, str]) -> int | None:
        raw = _header_value(headers, "content-range")
        if raw is None:
            return None
        match = _UNSATISFIED_RANGE_RE.match(raw.strip())
        return int(match.group(1)) if match is not None else None

    @staticmethod
    def _hash_file(path: Path, chunk_size: int = 1 << 20) -> str:
        hasher = hashlib.sha256()
        step = max(1, chunk_size)
        with path.open("rb") as fh:
            while True:
                block = fh.read(step)
                if not block:
                    break
                hasher.update(block)
        return hasher.hexdigest()


def _utc(now: datetime | None) -> datetime:
    """Normalize an optional datetime to aware UTC."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _default_free_space(path: Path) -> int:
    """Default disk probe: free bytes on the volume holding ``path``."""
    return int(shutil.disk_usage(path).free)
