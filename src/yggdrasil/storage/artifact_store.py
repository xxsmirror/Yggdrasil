"""ArtifactStore — local raw-material repository on disk.

Persists raw acquired bytes (HTML, JSON, PDF, video, ...) under a caller-provided
root directory using the canonical layout::

    <site_id>/<YYYY-MM-DD>/<sha256[:2]>/<artifact_id>.<ext>

The returned :class:`~yggdrasil.contracts.artifact.Artifact.storage_uri` is always
a **relative POSIX-style path** (forward slashes, no drive letter, no absolute
prefix) so it is safe to embed in portable metadata. Reads are guarded against
path traversal (``..``) and absolute-path escapes.

With ``compress=True`` (or env ``YGG_ARTIFACT_COMPRESS=1``) and ``zstandard``
installed, compressible text/JSON/XML snapshots are stored as ``.<ext>.zst``;
:meth:`ArtifactStore.read_bytes` transparently decompresses them back to the
exact original bytes. Without ``zstandard`` they gracefully fall back to raw
uncompressed files. Retention class (``"normal"`` default, or ``"diagnostic"``)
is persisted in a sidecar only for ``"diagnostic"`` snapshots.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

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

# Retention classes for snapshot lifecycle management.
RETENTION_NORMAL = "normal"
RETENTION_DIAGNOSTIC = "diagnostic"
RETENTION_CLASSES = frozenset({RETENTION_NORMAL, RETENTION_DIAGNOSTIC})

# Sidecar suffix used to persist non-default retention metadata. Normal
# snapshots write NO sidecar (absence of sidecar == "normal"), keeping the
# on-disk artifact tree free of extra files during normal operation.
META_SUFFIX = ".meta.json"

# Directory under the ArtifactStore root holding resumable download part files.
PARTS_DIR_NAME = ".parts"
# Default streaming chunk size for path-based commits (64 KiB).
DEFAULT_STREAM_CHUNK_SIZE = 64 * 1024

# Windows reserved device names (case-insensitive, also when carrying an extension).
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_SKIP_COMPRESS_EXTS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico",
        ".mp4", ".webm", ".mp3", ".m4a", ".wav", ".ogg",
        ".zip", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".7z", ".rar",
        ".pdf",
    }
)
_COMPRESSIBLE_EXTS = frozenset(
    {".html", ".htm", ".json", ".jsonl", ".txt", ".xml", ".csv", ".md", ".yaml", ".yml"}
)
_COMPRESSIBLE_MIMES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/xhtml+xml",
        "application/ld+json",
    }
)
_SKIP_COMPRESS_MIMES = frozenset(
    {
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/x-gzip",
        "application/zstd",
        "application/x-7z-compressed",
    }
)


def _base_mime(content_type: str) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def is_compressible(content_type: str, ext: str = "") -> bool:
    """Return ``True`` when payload bytes are text-like and worth Zstd compressing.

    Already-compressed media/archives (``.png``, ``.jpg``, ``.webp``, ``.mp4``,
    ``.zip``, ``.gz``, ``.zst``, ...) are never compressed a second time.
    """
    ext_norm = f".{ext.lstrip('.').lower()}" if ext else ""
    if ext_norm:
        if ext_norm in _SKIP_COMPRESS_EXTS:
            return False
        if ext_norm in _COMPRESSIBLE_EXTS:
            return True
    mime = _base_mime(content_type)
    if mime in _SKIP_COMPRESS_MIMES:
        return False
    if mime.startswith(("image/", "video/", "audio/")):
        return False
    if mime.startswith("text/") or mime in _COMPRESSIBLE_MIMES:
        return True
    if mime.endswith(("+json", "+xml")):
        return True
    mapped = _CONTENT_TYPE_EXT.get(mime, "bin")
    return f".{mapped}" in _COMPRESSIBLE_EXTS


def _get_zstd() -> Any | None:
    """Lazily import optional ``zstandard``; return ``None`` when not installed."""
    try:
        import zstandard
    except ImportError:
        return None
    return zstandard


def _ext_for(content_type: str, ext: str = "") -> str:
    if ext:
        return ext.lstrip(".")
    return _CONTENT_TYPE_EXT.get(_base_mime(content_type), "bin")


def _utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _sanitize_segment(value: str) -> str:
    """Sanitize/reject unsafe single path components (Windows-aware).

    Blocks path traversal (``..``, ``/``, ``\\``), escapes NTFS alternate data
    stream colons (``:`` -> ``_``), strips leading/trailing whitespace and
    trailing dots, and rejects Windows reserved device names (``CON``/``NUL``/
    ``COM1``... including extension-bearing forms like ``CON.txt``).
    """
    if not isinstance(value, str):
        raise ValueError(f"Unsafe path segment: {value!r}")
    if value in ("", ".", "..") or "/" in value or "\\" in value or value.startswith("~"):
        raise ValueError(f"Unsafe path segment: {value!r}")
    sanitized = value.replace(":", "_").strip().rstrip(". ")
    if (
        not sanitized
        or sanitized in (".", "..")
        or "/" in sanitized
        or "\\" in sanitized
        or sanitized.startswith("~")
    ):
        raise ValueError(f"Unsafe path segment: {value!r}")
    stem = sanitized.split(".", 1)[0].strip().upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"Unsafe Windows reserved path segment: {value!r}")
    return sanitized


class ArtifactStore:
    """Writes raw artifacts to disk and tracks their SHA-256 metadata.

    When ``compress`` is enabled (or env ``YGG_ARTIFACT_COMPRESS`` is truthy and
    ``compress`` is ``None``) and ``zstandard`` is installed, text/JSON/XML
    snapshots are transparently stored as ``.zst`` files. ``read_bytes()``
    always returns the original uncompressed bytes either way.
    """

    def __init__(self, root: Path, *, compress: bool | None = None) -> None:
        self.root = Path(root)
        if compress is not None:
            self.compress = compress
        else:
            raw_env = os.environ.get("YGG_ARTIFACT_COMPRESS", "")
            self.compress = raw_env.strip().lower() in ("1", "true", "yes", "on")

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
        retention_class: str = RETENTION_NORMAL,
    ) -> Artifact:
        """Persist ``data`` and return its :class:`Artifact` metadata.

        Compressible text/JSON/XML payloads are transparently Zstd-compressed
        on disk (``.<ext>.zst`` in ``storage_uri``) when ``zstandard`` is
        installed, and stored verbatim otherwise. ``content_hash`` and
        ``byte_size`` always describe the original uncompressed ``data``.
        """
        if retention_class not in RETENTION_CLASSES:
            raise ValueError(f"Unknown retention_class: {retention_class!r}")
        ts = _utc(fetched_at if fetched_at is not None else now)
        content_hash = hashlib.sha256(data).hexdigest()
        byte_size = len(data)
        extension = _ext_for(content_type, ext)

        payload = data
        compressed = False
        if self.compress and is_compressible(content_type, extension):
            zst = _get_zstd()
            if zst is not None:
                payload = zst.ZstdCompressor(level=3).compress(data)
                compressed = True

        art = _sanitize_segment(artifact_id)
        site = _sanitize_segment(site_id)
        file_name = f"{art}.{extension}" + (".zst" if compressed else "")
        date_part = ts.strftime("%Y-%m-%d")
        hash_prefix = content_hash[:2]

        storage_uri = PurePosixPath(site, date_part, hash_prefix, file_name)
        target = self.root.joinpath(*storage_uri.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)

        result = Artifact(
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
        if retention_class != RETENTION_NORMAL:
            self.set_retention_class(result, retention_class, now=ts)
        return result

    def save_from_path(
        self,
        source_path: str | Path,
        *,
        artifact_id: str,
        site_id: str,
        task_id: str,
        content_type: str,
        source_url: str | None = None,
        http_status: int | None = None,
        etag: str | None = None,
        fetched_at: datetime | None = None,
        now: datetime | None = None,
        ext: str = "",
        retention_class: str = RETENTION_NORMAL,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
        move: bool = False,
        chunk_size: int = DEFAULT_STREAM_CHUNK_SIZE,
    ) -> Artifact:
        """Stream a local file into the store without buffering it in memory.

        SHA-256 and byte size are computed in fixed-size chunks. With
        ``move=True`` the source is atomically renamed (``os.replace``) when on
        the same volume, falling back to a chunked copy + atomic replace across
        volumes; with ``move=False`` the source is left untouched and copied in
        chunks to a temporary file that is atomically renamed into place.
        """
        if retention_class not in RETENTION_CLASSES:
            raise ValueError(f"Unknown retention_class: {retention_class!r}")
        source = Path(source_path)
        if not source.is_file():
            raise FileNotFoundError(f"Source file does not exist: {source}")
        ts = _utc(fetched_at if fetched_at is not None else now)
        step = max(1, int(chunk_size))

        hasher = hashlib.sha256()
        byte_size = 0
        with source.open("rb") as src:
            while True:
                block = src.read(step)
                if not block:
                    break
                hasher.update(block)
                byte_size += len(block)
        content_hash = hasher.hexdigest()
        if expected_size is not None and byte_size != expected_size:
            raise ValueError(
                f"Size mismatch for {source}: expected {expected_size}, got {byte_size}"
            )
        if expected_sha256 is not None and content_hash != expected_sha256:
            raise ValueError(
                f"SHA-256 mismatch for {source}: expected {expected_sha256}, got {content_hash}"
            )

        extension = _ext_for(content_type, ext)
        art = _sanitize_segment(artifact_id)
        site = _sanitize_segment(site_id)
        compressed = False
        zst: Any | None = None
        if self.compress and is_compressible(content_type, extension):
            zst = _get_zstd()
            compressed = zst is not None

        file_name = f"{art}.{extension}" + (".zst" if compressed else "")
        date_part = ts.strftime("%Y-%m-%d")
        storage_uri = PurePosixPath(site, date_part, content_hash[:2], file_name)
        target = self.root.joinpath(*storage_uri.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(target.name + ".tmp")

        try:
            if compressed:
                assert zst is not None
                with source.open("rb") as src, tmp_path.open("wb") as dst:
                    compressor = zst.ZstdCompressor(level=3)
                    with compressor.stream_writer(dst, closefd=False) as writer:
                        while True:
                            block = src.read(step)
                            if not block:
                                break
                            writer.write(block)
                    dst.flush()
                    os.fsync(dst.fileno())
                os.replace(tmp_path, target)
                if move:
                    source.unlink(missing_ok=True)
            elif move:
                try:
                    os.replace(source, target)
                except OSError:
                    self._copy_file_atomic(source, target, tmp_path, step)
                    source.unlink(missing_ok=True)
            else:
                self._copy_file_atomic(source, target, tmp_path, step)
        except BaseException:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

        result = Artifact(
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
        if retention_class != RETENTION_NORMAL:
            self.set_retention_class(result, retention_class, now=ts)
        return result

    def commit_file(
        self,
        source_path: str | Path,
        **kwargs: Any,
    ) -> Artifact:
        """Atomically move/commit a completed local file into the store."""
        kwargs.setdefault("move", True)
        return self.save_from_path(source_path, **kwargs)

    @staticmethod
    def _copy_file_atomic(
        source: Path, target: Path, tmp_path: Path, chunk_size: int
    ) -> None:
        """Chunk-copy ``source`` to ``tmp_path`` and atomically rename to ``target``."""
        with source.open("rb") as src, tmp_path.open("wb") as dst:
            while True:
                block = src.read(chunk_size)
                if not block:
                    break
                dst.write(block)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp_path, target)

    def _locate_file(self, artifact_or_uri: Artifact | str | Path) -> Path | None:
        if isinstance(artifact_or_uri, Path):
            target = artifact_or_uri
        else:
            uri = (
                artifact_or_uri.storage_uri
                if isinstance(artifact_or_uri, Artifact)
                else artifact_or_uri
            )
            target = self._resolve_uri(uri)
        if target.is_file():
            return target
        if not target.name.endswith(".zst"):
            zst_sibling = target.with_name(target.name + ".zst")
            if zst_sibling.is_file():
                return zst_sibling
        return None

    def read_bytes(self, artifact: Artifact | str | Path) -> bytes:
        """Read original raw bytes for an artifact (transparently decompressing
        ``.zst`` snapshots and guarding against path traversal)."""
        target = self._locate_file(artifact)
        if target is None:
            if isinstance(artifact, Path):
                return artifact.read_bytes()
            # Raises FileNotFoundError with the original path for callers.
            return self._resolve_uri(artifact).read_bytes()
        raw = target.read_bytes()
        if not target.name.endswith(".zst"):
            return raw
        zst = _get_zstd()
        if zst is None:
            raise RuntimeError(
                f"Snapshot {target.name!r} is Zstandard-compressed (.zst) but the "
                "'zstandard' package is not installed. Install it with: "
                'python -m pip install -e ".[lake]"'
            )
        with zst.ZstdDecompressor().stream_reader(io.BytesIO(raw)) as reader:
            return reader.read()

    @staticmethod
    def meta_path_for(file_path: Path) -> Path:
        """Return the sidecar metadata path for an on-disk snapshot file."""
        return file_path.with_name(file_path.name + META_SUFFIX)

    def set_retention_class(
        self,
        artifact_or_uri: Artifact | str | Path,
        retention_class: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Set ``retention_class`` (``"normal"`` or ``"diagnostic"``) on a saved snapshot.

        ``"normal"`` is the default and needs no sidecar file (any existing
        sidecar is removed). Returns ``True`` when the snapshot file exists.
        """
        if retention_class not in RETENTION_CLASSES:
            raise ValueError(f"Unknown retention_class: {retention_class!r}")
        target = self._locate_file(artifact_or_uri)
        if target is None:
            return False
        meta = self.meta_path_for(target)
        if retention_class == RETENTION_NORMAL:
            meta.unlink(missing_ok=True)
            return True
        payload = {
            "retention_class": retention_class,
            "updated_at": _utc(now).isoformat(),
        }
        meta.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return True

    def get_retention_class(self, artifact_or_uri: Artifact | str | Path) -> str:
        """Return the effective retention class (defaults to ``"normal"``)."""
        target = self._locate_file(artifact_or_uri)
        if target is None:
            return RETENTION_NORMAL
        meta = self.meta_path_for(target)
        if not meta.is_file():
            return RETENTION_NORMAL
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return RETENTION_NORMAL
        value = data.get("retention_class") if isinstance(data, dict) else None
        return value if value in RETENTION_CLASSES else RETENTION_NORMAL
