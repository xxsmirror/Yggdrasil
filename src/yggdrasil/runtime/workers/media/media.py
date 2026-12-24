"""Media worker — claims ``worker_type="media"`` tasks and downloads payloads.

The media workshop is the throughput line for rich media and large files. Its
defining capabilities (Slice 4):

* **Worker isolation**: this module imports **zero** from the watch or graph
  workers; cross-workshop coordination happens purely through ``Task`` records
  in :class:`~yggdrasil.storage.task_store.TaskStore` (a graph connector can
  enqueue ``worker_type="media"`` tasks and this worker picks them up).
* **Resumable streaming downloads** via :class:`ResumableDownloader`:
  HTTP Range resume into a ``.part`` file, byte-count + SHA-256 verification,
  then a canonical commit through :class:`ArtifactStore`.
* **Long-task lease keep-alive**: the downloader renews the task lease while
  chunks stream, so big transfers are never mistaken for zombie tasks.
* **Disk safety valve**: an injectable free-space probe aborts downloads that
  would eat the disk head-room (graceful, recorded failure — never a crash loop).
* **External binary extension point**: :meth:`MediaWorker.run_binary` exposes
  the injectable :class:`BinaryRunner` (``yt-dlp`` / ``aria2``) so sites can
  declare ``external_bins`` without ever importing ``subprocess``.

Every success lands an :class:`Artifact` **and** a :class:`Record` plus an
``artifact_saved`` event; failures are classified and recorded via
``TaskStore.mark_failed`` (non-retryable for disk/contract problems).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from yggdrasil.contracts.event import Event
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers._dispatch import (
    new_id,
    utc_now,
)
from yggdrasil.runtime.workers.media.binary import BinaryRunner
from yggdrasil.runtime.workers.media.downloader import (
    DownloadError,
    InsufficientDiskSpaceError,
    ResumableDownloader,
)
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

# Default schema for media records when a task does not override it.
DEFAULT_MEDIA_SCHEMA = "media.file"
DEFAULT_MEDIA_VERSION = "1.0"


class MediaWorker:
    """Downloads media payloads for ``worker_type="media"`` tasks."""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        artifact_store: ArtifactStore,
        record_store: RecordStore,
        event_store: EventStore,
        downloader: ResumableDownloader | None = None,
        binary_runner: BinaryRunner | None = None,
        lease_owner: str | None = None,
        lease_ttl_seconds: int = 60,
        lease_renew_seconds: int = 60,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._task_store = task_store
        self._artifact_store = artifact_store
        self._record_store = record_store
        self._event_store = event_store
        if downloader is None:
            downloader = ResumableDownloader(artifact_store)
        self._downloader = downloader
        self._binary_runner = binary_runner
        self._lease_owner = lease_owner or f"media-{new_id()}"
        self._lease_ttl = lease_ttl_seconds
        self._lease_renew_seconds = lease_renew_seconds
        self._clock = clock  # injectable clock for deterministic lease renewal

    # -- external binary extension point ---------------------------------------

    def run_binary(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> Any:
        """Run an external binary (``yt-dlp`` / ``aria2`` ...) via the runner.

        The runner is injectable so tests stay offline; the real
        :class:`SubprocessBinaryRunner` is only constructed by callers that
        actually need it. Sites never call ``subprocess`` themselves.
        """
        if self._binary_runner is None:
            from yggdrasil.runtime.workers.media.binary import SubprocessBinaryRunner

            self._binary_runner = SubprocessBinaryRunner()
        return self._binary_runner.run(args, cwd=cwd, timeout=timeout, env=env)

    # -- task processing -------------------------------------------------------

    def _renew_lease(self, task: Task) -> Callable[[], None]:
        """Keep the long download's lease alive (anti-zombie safety valve).

        Each call to the returned closure fetches the **current** time from
        the injectable clock (defaulting to :func:`datetime.now` UTC), so
        lease renewal always uses a fresh timestamp — never a stale one
        captured at task start.
        """

        def _renew() -> None:
            now = self._clock() if self._clock is not None else datetime.now(UTC)
            self._task_store.renew_lease(
                task.task_id, self._lease_owner, self._lease_renew_seconds, now=now
            )

        return _renew

    def _process(self, task: Task, now: datetime) -> None:
        """Execute one claimed media task end-to-end."""
        params = task.params or {}
        url = str(params.get("url") or task.target_url or "")
        if not url:
            raise DownloadError(f"media task {task.task_id!r} has no download URL")
        content_type = str(params.get("content_type") or "application/octet-stream")
        expected_sha256 = params.get("expected_sha256")
        expected_size = params.get("expected_size")
        expected_size = int(expected_size) if expected_size is not None else None
        schema_id = str(params.get("schema_id") or DEFAULT_MEDIA_SCHEMA)
        schema_version = str(params.get("schema_version") or DEFAULT_MEDIA_VERSION)

        artifact = self._downloader.download(
            url=url,
            site_id=task.site_id,
            task_id=task.task_id,
            artifact_id=new_id("art_"),
            content_type=content_type,
            source_url=url,
            expected_size=expected_size,
            expected_sha256=(
                str(expected_sha256) if expected_sha256 is not None else None
            ),
            now=now,
            lease_renewer=self._renew_lease(task),
        )

        record = Record(
            record_id=new_id("rec_"),
            site_id=task.site_id,
            task_id=task.task_id,
            artifact_id=artifact.artifact_id,
            schema_id=schema_id,
            schema_version=schema_version,
            entity_key=url,
            content_hash=artifact.content_hash,
            data={
                "url": url,
                "artifact_id": artifact.artifact_id,
                "storage_uri": artifact.storage_uri,
                "byte_size": artifact.byte_size,
                "content_type": artifact.content_type,
            },
            extracted_at=artifact.fetched_at,
        )
        self._record_store.save(record)
        self._event_store.append(
            Event(
                event_id=new_id(),
                event_type="artifact_saved",
                severity="info",
                site_id=task.site_id,
                task_id=task.task_id,
                message=f"downloaded {url} ({artifact.byte_size} bytes)",
                metadata={
                    "artifact_id": artifact.artifact_id,
                    "storage_uri": artifact.storage_uri,
                    "byte_size": artifact.byte_size,
                },
                created_at=artifact.fetched_at,
            )
        )
        self._task_store.mark_succeeded(task.task_id, self._lease_owner, now=now)

    def _record_failure(self, task: Task, exc: BaseException, now: datetime) -> None:
        """Classify ``exc`` and record it; disk exhaustion is a final stop."""
        message = f"{type(exc).__name__}: {exc}"
        # Download failures (timeouts, disconnects, corruption) are transient and
        # worth a retry; running out of disk head-room will not fix itself.
        retryable = not isinstance(exc, InsufficientDiskSpaceError)
        self._task_store.mark_failed(
            task.task_id, self._lease_owner, message, retryable=retryable, now=now
        )

    def run_once(self, now: datetime | None = None) -> Task | None:
        """Claim and process a single media task (or return ``None`` when idle)."""
        ts = utc_now(now)
        task = self._task_store.claim_next(
            "media", self._lease_owner, lease_ttl_seconds=self._lease_ttl, now=ts
        )
        if task is None:
            return None
        try:
            self._process(task, ts)
        except Exception as exc:  # noqa: BLE001 - classified & recorded below
            self._record_failure(task, exc, ts)
        return task

    def run_until_empty(
        self,
        max_tasks: int = 1000,
        now: datetime | None = None,
    ) -> list[Task]:
        """Process media tasks until the queue is empty or ``max_tasks`` reached."""
        processed: list[Task] = []
        for _ in range(max(0, max_tasks)):
            task = self.run_once(now=now)
            if task is None:
                break
            processed.append(task)
        return processed
