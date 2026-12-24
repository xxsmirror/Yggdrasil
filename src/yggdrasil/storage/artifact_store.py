"""ArtifactStore — local raw-material repository on disk.

Persists raw acquired bytes (HTML, JSON, PDF, video, ...) under a caller-provided
root directory using the canonical layout::

    <site_id>/<YYYY-MM-DD>/<sha256[:2]>/<artifact_id>.<ext>

The returned :class:`~yggdrasil.contracts.artifact.Artifact.storage_uri` is always
a **relative POSIX-style path** (forward slashes, no drive letter, no absolute
prefix) so it is safe to embed in portable metadata. Reads are guarded against
path traversal (``..``) and absolute-path escapes.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from yggdrasil.contracts.artifact import Artifact

# Map common content types to file extensions; unknown types fall back to "bin".
_CONTENT_TYPE_EXT: dict[str, str] = {
    "text/html": "html",
    "application/xhtml+xml": "html",
    "application/json": "json",
    "application/pdf": "pdf",
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "text/plain": "txt",
    "text/csv": "csv",
    "application/xml": "xml",
    "text/xml": "xml",
    "application/octet-stream": "bin",
}


def _ext_for(content_type: str, ext: str = "") -> str:
    if ext:
        return ext.lstrip(".")
    return _CONTENT_TYPE_EXT.get(content_type, "bin")


def _utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _sanitize_segment(value: str) -> str:
    """Reject path-traversal / absolute segments in a single path component."""
    if value in ("", ".", "..") or "/" in value or "\\" in value or value.startswith("~"):
        raise ValueError(f"Unsafe path segment: {value!r}")
    return value


class ArtifactStore:
    """Writes raw artifacts to disk and tracks their SHA-256 metadata."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _resolve_uri(self, storage_uri: str) -> Path:
        """Resolve a relative ``storage_uri`` to an absolute path inside root,
        refusing any traversal that escapes the root directory."""
        posix = PurePosixPath(storage_uri)
        if posix.is_absolute() or ".." in posix.parts:
            raise ValueError(f"Unsafe storage_uri: {storage_uri!r}")
        target = self.root.joinpath(*posix.parts)
        try:
            target.resolve().relative_to(self.root.resolve())
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"storage_uri escapes root: {storage_uri!r}") from exc
        return target

    def save(
        self,
        artifact_id: str,
        site_id: str,
        task_id: str,
        data: bytes,
        content_type: str,
        source_url: str | None = None,
        http_status: int | None = None,
        etag: str | None = None,
        fetched_at: datetime | None = None,
        now: datetime | None = None,
        ext: str = "",
    ) -> Artifact:
        """Persist ``data`` and return its :class:`Artifact` metadata."""
        ts = _utc(fetched_at if fetched_at is not None else now)
        content_hash = hashlib.sha256(data).hexdigest()
        byte_size = len(data)
        extension = _ext_for(content_type, ext)

        site = _sanitize_segment(site_id)
        art = _sanitize_segment(artifact_id)
        date_part = ts.strftime("%Y-%m-%d")
        hash_prefix = content_hash[:2]

        storage_uri = PurePosixPath(site, date_part, hash_prefix, f"{art}.{extension}")
        target = self.root.joinpath(*storage_uri.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

        return Artifact(
            artifact_id=art,
            site_id=site,
            task_id=task_id,
            source_url=source_url,
            content_type=content_type,
            http_status=http_status,
            etag=etag,
            content_hash=content_hash,
            byte_size=byte_size,
            storage_uri=storage_uri.as_posix(),
            fetched_at=ts,
        )

    def read_bytes(self, artifact: Artifact) -> bytes:
        """Read the raw bytes for an :class:`Artifact`, guarding against
        path traversal in its ``storage_uri``."""
        target = self._resolve_uri(artifact.storage_uri)
        return target.read_bytes()
