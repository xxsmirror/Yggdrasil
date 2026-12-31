"""Lake manifest (``<data_dir>/lake/manifest.json``) with atomic writes.

The manifest is the authoritative catalog of cold-layer Parquet files and the
per-``schema_id`` high-water mark ``archived_before_utc``. A downstream
read-only search engine (e.g. Mimir) achieves zero-gap, zero-overlap stitching
using the strict half-open split:

* Cold layer (Parquet): ``extracted_at <  archived_before_utc``
* Hot layer (SQLite ``records``): ``extracted_at >= archived_before_utc``

Only batch files listed in ``manifest.json`` are part of the committed dataset,
so a crash after writing a Parquet file but before replacing the manifest never
exposes an uncommitted batch to readers.

Pure stdlib module: safe to import anywhere without ``pyarrow``.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

LAKE_FORMAT_VERSION = 1
LAKE_DIRNAME = "lake"
MANIFEST_FILENAME = "manifest.json"


def lake_root(data_dir: str | Path) -> Path:
    """Return ``<data_dir>/lake``."""
    return Path(data_dir) / LAKE_DIRNAME


def manifest_path(data_dir: str | Path) -> Path:
    """Return ``<data_dir>/lake/manifest.json``."""
    return lake_root(data_dir) / MANIFEST_FILENAME


def empty_manifest() -> dict[str, Any]:
    """Return a fresh empty manifest structure."""
    return {
        "format_version": LAKE_FORMAT_VERSION,
        "updated_at": None,
        "watermarks": {},
        "rollups": [],
    }


def normalize_manifest(raw: dict[str, Any]) -> dict[str, Any]:
    """Fill optional containers on a loaded manifest dict (non-mutating)."""
    out = dict(raw)
    out["format_version"] = int(out.get("format_version") or LAKE_FORMAT_VERSION)
    out.setdefault("updated_at", None)
    out["watermarks"] = dict(out.get("watermarks") or {})
    out["rollups"] = list(out.get("rollups") or [])
    return out


def load_manifest(data_dir: str | Path) -> dict[str, Any]:
    """Load ``lake/manifest.json`` or return an empty manifest when absent.

    Raises ``ValueError`` if the file exists but is not a JSON object of a
    supported ``format_version``.
    """
    path = manifest_path(data_dir)
    if not path.is_file():
        return empty_manifest()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid lake manifest (expected JSON object): {path}")
    version = int(raw.get("format_version") or LAKE_FORMAT_VERSION)
    if version > LAKE_FORMAT_VERSION:
        raise ValueError(
            f"Unsupported lake manifest format_version={version} (max {LAKE_FORMAT_VERSION})"
        )
    return normalize_manifest(raw)


def save_manifest(
    data_dir: str | Path,
    manifest: dict[str, Any],
    *,
    now_iso: str | None = None,
) -> Path:
    """Atomically persist ``manifest.json`` via ``.tmp`` + ``os.replace``.

    Writes and fsyncs a temporary file in the same directory before replacing
    the target so readers never observe a half-written JSON document and an
    exception during serialization leaves the prior manifest untouched.
    """
    target = manifest_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = copy.deepcopy(normalize_manifest(manifest))
    if now_iso is not None:
        payload["updated_at"] = now_iso

    tmp_path = target.with_name(target.name + ".tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        # Never leave a stale tmp behind that could confuse a later run, and
        # never remove the committed manifest itself on failure.
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return target


def get_watermark(manifest: dict[str, Any], schema_id: str) -> str | None:
    """Return ``archived_before_utc`` (ISO-8601 UTC string) for ``schema_id``."""
    entry = (manifest.get("watermarks") or {}).get(schema_id)
    if not isinstance(entry, dict):
        return None
    value = entry.get("archived_before_utc")
    return str(value) if value else None


def advance_watermark(
    manifest: dict[str, Any],
    schema_id: str,
    archived_before_utc: str,
) -> None:
    """Ensure ``watermarks[schema_id].archived_before_utc`` is at least ``value``.

    ISO-8601 strings produced with a fixed UTC offset compare chronologically.
    """
    watermarks = manifest.setdefault("watermarks", {})
    entry = watermarks.setdefault(schema_id, {"archived_before_utc": None, "batches": []})
    entry.setdefault("batches", [])
    prev = entry.get("archived_before_utc")
    if prev is None or archived_before_utc > str(prev):
        entry["archived_before_utc"] = archived_before_utc


def append_batch(
    manifest: dict[str, Any],
    schema_id: str,
    batch: dict[str, Any],
) -> None:
    """Append (or idempotently replace by ``path``) a committed detail batch."""
    watermarks = manifest.setdefault("watermarks", {})
    entry = watermarks.setdefault(
        schema_id, {"archived_before_utc": None, "batches": []}
    )
    batches = list(entry.get("batches") or [])
    target_path = batch.get("path")
    batches = [b for b in batches if b.get("path") != target_path]
    batches.append(dict(batch))
    entry["batches"] = batches


def upsert_rollup_entry(
    manifest: dict[str, Any],
    entry: dict[str, Any],
) -> None:
    """Insert or replace a rollup catalog entry (keyed by ``path``)."""
    rollups = manifest.setdefault("rollups", [])
    path = entry.get("path")
    manifest["rollups"] = [
        r for r in rollups if r.get("path") != path
    ] + [dict(entry)]
