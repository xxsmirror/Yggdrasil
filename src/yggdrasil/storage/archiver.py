"""Two-phase atomic cold-layer Parquet (Zstd) archiver.

Pure Python API (no Typer dependency): :func:`run_storage_archive`.

Crash-safety & zero-gap ordering:
1. Write each ``*.parquet.tmp``, read it back to verify row count, then
   ``os.replace`` it to its final Hive partition path. Entity static cards are
   deduplicated/merged into ``entities.parquet`` atomically as well.
2. Atomically update ``lake/manifest.json`` (batches + monotonic
   ``archived_before_utc`` watermark).
3. ONLY AFTER steps 1 and 2 succeed, delete the exact archived ``record_id``
   set from SQLite ``records`` (never touching ``entity_latest``) and run
   ``PRAGMA incremental_vacuum``.

If any write/rename/manifest step raises, no hot rows are deleted and the prior
``manifest.json`` is left byte-for-byte intact. Unreferenced Parquet files from
an interrupted run are ignored by readers because ``manifest.json`` batches are
the authoritative file list.

``pyarrow`` is imported lazily inside functions ONLY — importing this module,
``storage/__init__.py`` or ``record_store`` never requires ``[lake]``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from yggdrasil.storage.lock import maintenance_lock
from yggdrasil.storage.manifest import (
    advance_watermark,
    append_batch,
    lake_root,
    load_manifest,
    save_manifest,
)
from yggdrasil.storage.policy import StoragePolicy

PROMOTED_SCHEMA_IDS = frozenset({"ranking.item", "ranking.intraday"})
PROMOTED_DATA_KEYS = (
    "board",
    "rank",
    "title",
    "url",
    "metric_name",
    "metric_value",
    "summary",
    "tags",
)
LAKE_TIER_COLD = "cold"
GRANULARITY_DETAIL = "detail"
PENDING_ARCHIVE_FILENAME = "archive-pending.json"
DEFAULT_ARCHIVE_BATCH_SIZE = 2000
_SCHEMA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def validate_schema_id(schema_id: str) -> str:
    """Validate a ``schema_id`` before it is used in any lake path segment."""
    if not isinstance(schema_id, str) or not schema_id:
        raise ValueError(f"Unsafe schema_id: {schema_id!r}")
    if (
        ".." in schema_id
        or "/" in schema_id
        or "\\" in schema_id
        or ":" in schema_id
        or "\x00" in schema_id
    ):
        raise ValueError(
            f"Unsafe schema_id (path traversal/separator rejected): {schema_id!r}"
        )
    if not _SCHEMA_ID_RE.match(schema_id):
        raise ValueError(f"Unsafe schema_id (invalid characters): {schema_id!r}")
    return schema_id


def _validate_site_segment(site_id: str) -> str:
    """Reject path traversal in the ``site_id`` path component used by entity cards."""
    if not site_id or site_id in (".", "..") or "/" in site_id or "\\" in site_id:
        raise ValueError(f"Unsafe site_id path segment: {site_id!r}")
    if ".." in site_id:
        raise ValueError(f"Unsafe site_id path segment: {site_id!r}")
    return site_id


def _sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    """Compute SHA-256 of an on-disk file in fixed-size chunks (constant memory)."""
    hasher = hashlib.sha256()
    step = max(1, chunk_size)
    with path.open("rb") as fh:
        while True:
            block = fh.read(step)
            if not block:
                break
            hasher.update(block)
    return hasher.hexdigest()


def _stable_batch_id(schema_id: str, record_ids: list[str]) -> str:
    """Deterministic batch id derived from the archived record_id set."""
    hasher = hashlib.sha256()
    hasher.update(schema_id.encode("utf-8"))
    for record_id in sorted(str(rid) for rid in record_ids):
        hasher.update(b"\x00")
        hasher.update(record_id.encode("utf-8"))
    return "batch-" + hasher.hexdigest()[:24]


def _require_pyarrow() -> tuple[Any, Any]:
    """Import ``pyarrow`` lazily or raise a friendly ``[lake]`` install error."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError(
            "Cold-layer archive/rollup requires pyarrow from the [lake] extra. "
            'Install it first: python -m pip install -e ".[lake]"'
        ) from exc
    return pa, pq


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def records_db_path(data_dir: str | Path) -> Path | None:
    """Locate ``records.db`` in root or ``db/`` subdirectory."""
    root = Path(data_dir)
    for candidate in (root / "records.db", root / "db" / "records.db"):
        if candidate.is_file():
            return candidate
    return None


def _connect_sqlite(db_path: Path, *, readonly: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000;")
    if readonly:
        conn.execute("PRAGMA query_only = ON;")
    else:
        conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1;",
        (table,),
    ).fetchone()
    return row is not None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _to_tags(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)] if str(value) else []


def _extra_json(data: dict[str, Any]) -> str:
    extra = {k: v for k, v in data.items() if k not in PROMOTED_DATA_KEYS}
    return json.dumps(extra, ensure_ascii=False, sort_keys=True, default=str)


def _sort_key(row: dict[str, Any], has_board: bool) -> tuple[Any, ...]:
    ts = row["_dt"]
    if has_board:
        board = row["data"].get("board")
        return (row["site_id"], "" if board is None else str(board), row["entity_key"], ts, row["record_id"])
    return (row["site_id"], row["entity_key"], ts, row["record_id"])


def record_table_schema(pa: Any, promoted: bool) -> Any:
    """Explicit Arrow schema for archived record detail tables."""
    meta = [
        pa.field("record_id", pa.string(), nullable=False),
        pa.field("site_id", pa.string(), nullable=False),
        pa.field("task_id", pa.string()),
        pa.field("artifact_id", pa.string()),
        pa.field("schema_id", pa.string(), nullable=False),
        pa.field("schema_version", pa.string()),
        pa.field("entity_key", pa.string(), nullable=False),
        pa.field("content_hash", pa.string()),
        pa.field("extracted_at", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
    if promoted:
        meta.extend(
            [
                pa.field("board", pa.string()),
                pa.field("rank", pa.int64()),
                pa.field("title", pa.string()),
                pa.field("url", pa.string()),
                pa.field("metric_name", pa.string()),
                pa.field("metric_value", pa.float64()),
                pa.field("summary", pa.string()),
                pa.field("tags", pa.list_(pa.string())),
                pa.field("extra_json", pa.string()),
            ]
        )
    else:
        meta.append(pa.field("data_json", pa.string(), nullable=False))
    return pa.schema(meta)


def entities_table_schema(pa: Any) -> Any:
    """Explicit Arrow schema for static entity card tables."""
    return pa.schema(
        [
            pa.field("site_id", pa.string(), nullable=False),
            pa.field("schema_id", pa.string(), nullable=False),
            pa.field("entity_key", pa.string(), nullable=False),
            pa.field("title", pa.string()),
            pa.field("url", pa.string()),
            pa.field("summary", pa.string()),
            pa.field("tags", pa.list_(pa.string())),
            pa.field("first_seen_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("last_seen_at", pa.timestamp("us", tz="UTC"), nullable=False),
        ]
    )


def write_parquet_atomic(
    target: Path,
    table: Any,
    *,
    pq: Any,
    expected_rows: int,
) -> tuple[str, int]:
    """Write ``.parquet.tmp`` -> verify read-back row count -> atomic ``os.replace``.

    Returns ``(sha256_hex, byte_size)`` of the committed Parquet file. On any
    failure the temporary file is removed and ``target`` (if pre-existing) is
    never partially overwritten.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(target.name + ".tmp")
    try:
        pq.write_table(table, str(tmp_path), compression="zstd")
        verify_table = pq.read_table(str(tmp_path))
        if verify_table.num_rows != expected_rows:
            raise RuntimeError(
                f"Parquet row-count verification failed for {target}: "
                f"expected {expected_rows}, read back {verify_table.num_rows}"
            )
        del verify_table
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    digest = _sha256_file(target)
    return digest, target.stat().st_size


def build_record_table(rows: list[dict[str, Any]], *, promoted: bool, pa: Any) -> Any:
    """Convert parsed SQLite row dicts into a sorted, strongly typed Arrow table."""
    rows = sorted(rows, key=lambda r: _sort_key(r, promoted))
    cols: dict[str, list[Any]] = {
        name: []
        for name in (
            "record_id", "site_id", "task_id", "artifact_id", "schema_id",
            "schema_version", "entity_key", "content_hash", "extracted_at",
        )
    }
    extra_cols: dict[str, list[Any]] = {}
    if promoted:
        for key in PROMOTED_DATA_KEYS:
            extra_cols[key] = []
        extra_cols["extra_json"] = []
    else:
        extra_cols["data_json"] = []

    for r in rows:
        cols["record_id"].append(r["record_id"])
        cols["site_id"].append(r["site_id"])
        cols["task_id"].append(r["task_id"])
        cols["artifact_id"].append(r["artifact_id"])
        cols["schema_id"].append(r["schema_id"])
        cols["schema_version"].append(r["schema_version"])
        cols["entity_key"].append(r["entity_key"])
        cols["content_hash"].append(r["content_hash"])
        cols["extracted_at"].append(r["_dt"])
        data = r["data"]
        if promoted:
            extra_cols["board"].append(_to_str(data.get("board")))
            extra_cols["rank"].append(_to_int(data.get("rank")))
            extra_cols["title"].append(_to_str(data.get("title")))
            extra_cols["url"].append(_to_str(data.get("url")))
            extra_cols["metric_name"].append(_to_str(data.get("metric_name")))
            extra_cols["metric_value"].append(_to_float(data.get("metric_value")))
            extra_cols["summary"].append(_to_str(data.get("summary")))
            extra_cols["tags"].append(_to_tags(data.get("tags")))
            extra_cols["extra_json"].append(_extra_json(data))
        else:
            extra_cols["data_json"].append(
                json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
            )

    cols.update(extra_cols)
    schema = record_table_schema(pa, promoted)
    return pa.Table.from_pydict(cols, schema=schema)


def _entity_card_from_row(row: dict[str, Any]) -> dict[str, Any]:
    data = row["data"]
    return {
        "site_id": row["site_id"],
        "schema_id": row["schema_id"],
        "entity_key": row["entity_key"],
        "title": _to_str(data.get("title")),
        "url": _to_str(data.get("url")),
        "summary": _to_str(data.get("summary")),
        "tags": _to_tags(data.get("tags")),
        "first_seen_at": row["_dt"],
        "last_seen_at": row["_dt"],
        "_latest_dt": row["_dt"],
        "_latest_rid": row["record_id"],
    }


def _merge_card(existing: dict[str, Any] | None, incoming: dict[str, Any]) -> dict[str, Any]:
    if existing is None:
        return dict(incoming)
    inc_newer = (incoming["_latest_dt"], incoming["_latest_rid"]) >= (
        existing["_latest_dt"], existing["_latest_rid"]
    )
    primary, fallback = (incoming, existing) if inc_newer else (existing, incoming)
    merged = dict(primary)
    for field_name in ("title", "url", "summary", "tags"):
        if merged.get(field_name) is None:
            merged[field_name] = fallback.get(field_name)
    merged["first_seen_at"] = min(existing["first_seen_at"], incoming["first_seen_at"])
    merged["last_seen_at"] = max(existing["last_seen_at"], incoming["last_seen_at"])
    return merged


def update_entity_cards(
    root: Path,
    rows: list[dict[str, Any]],
    *,
    pa: Any,
    pq: Any,
) -> tuple[list[str], int]:
    """Upsert deduplicated static entity cards per ``(schema_id, site_id)``.

    Returns ``(written_relative_paths, total_cards_in_written_files)``.
    """
    grouped: dict[tuple[str, str], dict[tuple[str, str, str], dict[str, Any]]] = defaultdict(dict)
    for row in rows:
        schema_segment = validate_schema_id(str(row["schema_id"]))
        site_segment = _validate_site_segment(str(row["site_id"]))
        key = (site_segment, schema_segment, row["entity_key"])
        bucket = grouped[(schema_segment, site_segment)]
        card = _entity_card_from_row(row)
        bucket[key] = _merge_card(bucket.get(key), card)

    written_paths: list[str] = []
    total_cards = 0
    for (schema_id, site_id), cards_map in sorted(grouped.items()):
        target = (
            lake_root(root)
            / "entities"
            / f"schema_id={schema_id}"
            / f"site_id={site_id}"
            / "entities.parquet"
        )
        merged_cards: dict[tuple[str, str, str], dict[str, Any]] = {}
        if target.is_file():
            for old in pq.read_table(str(target)).to_pylist():
                fdt = _to_utc(old["first_seen_at"])
                ldt = _to_utc(old["last_seen_at"])
                old_card = {
                    **old,
                    "first_seen_at": fdt,
                    "last_seen_at": ldt,
                    "_latest_dt": ldt,
                    "_latest_rid": "",
                }
                merged_cards[(old["site_id"], old["schema_id"], old["entity_key"])] = old_card
        for key, card in cards_map.items():
            merged_cards[key] = _merge_card(merged_cards.get(key), card)

        ordered = sorted(
            merged_cards.values(),
            key=lambda c: (c["site_id"], c["entity_key"]),
        )
        cols = {
            name: [c[name] for c in ordered]
            for name in (
                "site_id", "schema_id", "entity_key", "title", "url",
                "summary", "tags", "first_seen_at", "last_seen_at",
            )
        }
        table = pa.Table.from_pydict(cols, schema=entities_table_schema(pa))
        write_parquet_atomic(target, table, pq=pq, expected_rows=len(ordered))
        written_paths.append(target.relative_to(root).as_posix())
        total_cards += len(ordered)
    return written_paths, total_cards


def _delete_hot_record_ids(db_path: Path, record_ids: list[str]) -> int:
    if not record_ids:
        return 0
    deleted = 0
    conn = _connect_sqlite(db_path, readonly=False)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE;")
        try:
            for start in range(0, len(record_ids), 500):
                chunk = record_ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur.execute(
                    f"DELETE FROM records WHERE record_id IN ({placeholders});",
                    chunk,
                )
                deleted += max(cur.rowcount, 0)
            cur.execute("COMMIT;")
        except Exception:
            cur.execute("ROLLBACK;")
            raise
        cur.close()
        conn.execute("PRAGMA incremental_vacuum;")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        conn.close()
    return deleted


@dataclass
class ArchiveReport:
    """Summary of an archive run (or dry-run preview)."""

    dry_run: bool = False
    cutoff_by_schema: dict[str, str] = field(default_factory=dict)
    rows_by_schema: dict[str, int] = field(default_factory=dict)
    batches_written: int = 0
    rows_archived: int = 0
    hot_rows_deleted: int = 0
    entity_files_updated: int = 0
    entity_cards: int = 0
    parquet_bytes_written: int = 0
    detail_paths: list[str] = field(default_factory=list)
    entity_paths: list[str] = field(default_factory=list)
    manifest_updated: bool = False
    vacuum_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pending_archive_path(root: Path) -> Path:
    return lake_root(root) / PENDING_ARCHIVE_FILENAME


def _write_pending_archive(root: Path, payload: dict[str, Any]) -> Path:
    """Atomically write the pending-hot-deletion journal before manifest commit."""
    target = _pending_archive_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(target.name + ".tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return target


def _recover_pending_archive(
    root: Path,
    manifest: dict[str, Any],
    db_path: Path,
    *,
    report: ArchiveReport,
) -> None:
    """Finish or discard an interrupted Stage 3 hot-row deletion.

    If the pending batches were already committed to ``manifest.json``, delete
    their exact hot ``record_ids`` now (idempotent); if the manifest was never
    committed (crash before manifest replace), discard the journal and leave
    hot rows untouched (orphan Parquet files are ignored by readers).
    """
    pending_path = _pending_archive_path(root)
    if not pending_path.is_file():
        return
    try:
        payload = json.loads(pending_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("pending archive journal is not a JSON object")
    except Exception as exc:
        pending_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"invalid pending archive journal {pending_path}: {exc}"
        ) from exc

    committed = True
    for item in payload.get("batches") or []:
        sid = str(item.get("schema_id", ""))
        entry = (manifest.get("watermarks") or {}).get(sid) or {}
        known = {
            (b.get("batch_id"), b.get("path"))
            for b in (entry.get("batches") or [])
        }
        if (item.get("batch_id"), item.get("path")) not in known:
            committed = False
            break
    record_ids = [str(rid) for rid in (payload.get("record_ids") or [])]
    if committed and record_ids:
        report.hot_rows_deleted += _delete_hot_record_ids(db_path, record_ids)
    pending_path.unlink(missing_ok=True)


def run_storage_archive(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    older_than_days: int | None = None,
    schema_id: str | None = None,
    batch_size: int = DEFAULT_ARCHIVE_BATCH_SIZE,
) -> ArchiveReport:
    """Run cold archive under the cross-process maintenance lock (unless ``dry_run``)."""
    root = Path(data_dir)
    guard = maintenance_lock(root) if not dry_run else nullcontext()
    with guard:
        return _run_storage_archive_impl(
            root,
            policy,
            dry_run=dry_run,
            now=now,
            older_than_days=older_than_days,
            schema_id=schema_id,
            batch_size=batch_size,
        )


def _archive_dry_run(
    conn: sqlite3.Connection,
    schema_ids: list[str],
    pol: StoragePolicy,
    ts: datetime,
    older_than_days: int | None,
    step: int,
    report: ArchiveReport,
) -> ArchiveReport:
    """Stream hot rows in cursor chunks and preview archive counts (read-only)."""
    for sid in schema_ids:
        ret_pol = pol.resolve(schema_id=sid)
        days = older_than_days if older_than_days is not None else ret_pol.hot_days
        cutoff_dt = ts - timedelta(days=days)
        cutoff_iso = cutoff_dt.isoformat()
        report.cutoff_by_schema[sid] = cutoff_iso
        cur = conn.cursor()
        cur.execute(
            "SELECT record_id, site_id, schema_id, entity_key, extracted_at "
            "FROM records WHERE schema_id = ? AND extracted_at < ? "
            "ORDER BY extracted_at ASC, record_id ASC;",
            (sid, cutoff_iso),
        )
        count = 0
        months: set[tuple[int, int]] = set()
        entity_keys: set[tuple[str, str, str]] = set()
        while True:
            chunk = cur.fetchmany(step)
            if not chunk:
                break
            count += len(chunk)
            for row in chunk:
                dt = _to_utc(datetime.fromisoformat(str(row["extracted_at"])))
                months.add((dt.year, dt.month))
                entity_keys.add(
                    (str(row["site_id"]), sid, str(row["entity_key"]))
                )
        cur.close()
        report.rows_by_schema[sid] = count
        report.rows_archived += count
        report.entity_cards += len(entity_keys)
        for ym in sorted(months):
            report.detail_paths.append(
                f"lake/records/schema_id={sid}/year={ym[0]:04d}/month={ym[1]:02d}/"
                "part-<batch_id>.parquet"
            )
    report.detail_paths = sorted(report.detail_paths)
    report.batches_written = len(report.detail_paths)
    return report


def _run_storage_archive_impl(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    older_than_days: int | None = None,
    schema_id: str | None = None,
    batch_size: int = DEFAULT_ARCHIVE_BATCH_SIZE,
) -> ArchiveReport:
    """Archive hot ``records`` rows with ``extracted_at < cutoff`` into Parquet.

    ``cutoff = now - timedelta(days=hot_days)`` resolved per ``schema_id`` from
    ``policy.resolve(schema_id=...)`` unless ``older_than_days`` overrides it.
    Hot rows are streamed from SQLite in ``batch_size`` chunks so memory stays
    bounded regardless of total archive size.
    """
    pa, pq = _require_pyarrow()
    root = Path(data_dir)
    pol = policy or StoragePolicy()
    ts = _to_utc(now)
    report = ArchiveReport(dry_run=dry_run)
    step = max(1, int(batch_size))
    if schema_id is not None:
        schema_id = validate_schema_id(schema_id)

    db_path = records_db_path(root)
    if db_path is None:
        return report

    manifest = load_manifest(root)
    if not dry_run:
        _recover_pending_archive(root, manifest, db_path, report=report)

    conn = _connect_sqlite(db_path, readonly=dry_run)
    try:
        if not _has_table(conn, "records"):
            return report
        if schema_id is not None:
            schema_ids = [schema_id]
        else:
            schema_ids = [
                validate_schema_id(str(r[0]))
                for r in conn.execute(
                    "SELECT DISTINCT schema_id FROM records ORDER BY schema_id;"
                ).fetchall()
            ]

        if dry_run:
            return _archive_dry_run(
                conn, schema_ids, pol, ts, older_than_days, step, report
            )

        # ---- Stage 1: stream hot rows in chunks, write + verify Parquet ----
        detail_entries: dict[str, list[dict[str, Any]]] = {}
        record_ids: list[str] = []
        touched_entity_paths: set[str] = set()

        for sid in schema_ids:
            ret_pol = pol.resolve(schema_id=sid)
            days = older_than_days if older_than_days is not None else ret_pol.hot_days
            cutoff_dt = ts - timedelta(days=days)
            cutoff_iso = cutoff_dt.isoformat()
            report.cutoff_by_schema[sid] = cutoff_iso
            promoted = sid in PROMOTED_SCHEMA_IDS
            entries: list[dict[str, Any]] = []
            schema_rows = 0

            cur = conn.cursor()
            cur.execute(
                "SELECT record_id, site_id, task_id, artifact_id, schema_id, "
                "schema_version, entity_key, content_hash, data, extracted_at "
                "FROM records WHERE schema_id = ? AND extracted_at < ? "
                "ORDER BY extracted_at ASC, record_id ASC;",
                (sid, cutoff_iso),
            )
            while True:
                raw_chunk = cur.fetchmany(step)
                if not raw_chunk:
                    break
                chunk_rows: list[dict[str, Any]] = []
                for r in raw_chunk:
                    dt = _to_utc(datetime.fromisoformat(str(r["extracted_at"])))
                    chunk_rows.append(
                        {
                            "record_id": r["record_id"],
                            "site_id": r["site_id"],
                            "task_id": r["task_id"],
                            "artifact_id": r["artifact_id"],
                            "schema_id": r["schema_id"],
                            "schema_version": r["schema_version"],
                            "entity_key": r["entity_key"],
                            "content_hash": r["content_hash"],
                            "data": json.loads(r["data"]),
                            "_dt": dt,
                        }
                    )
                schema_rows += len(chunk_rows)
                report.rows_archived += len(chunk_rows)
                chunk_record_ids = [str(row["record_id"]) for row in chunk_rows]
                record_ids.extend(chunk_record_ids)
                chunk_batch_id = _stable_batch_id(sid, chunk_record_ids)

                by_month: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
                for row in chunk_rows:
                    by_month[(row["_dt"].year, row["_dt"].month)].append(row)
                for (year, month), part_rows in sorted(by_month.items()):
                    target = (
                        lake_root(root)
                        / "records"
                        / f"schema_id={sid}"
                        / f"year={year:04d}"
                        / f"month={month:02d}"
                        / f"part-{chunk_batch_id}.parquet"
                    )
                    table = build_record_table(part_rows, promoted=promoted, pa=pa)
                    digest, size = write_parquet_atomic(
                        target, table, pq=pq, expected_rows=len(part_rows)
                    )
                    rel_path = target.relative_to(root).as_posix()
                    times = [row["_dt"] for row in part_rows]
                    entries.append(
                        {
                            "batch_id": chunk_batch_id,
                            "path": rel_path,
                            "rows": len(part_rows),
                            "min_extracted_at": min(times).isoformat(),
                            "max_extracted_at": max(times).isoformat(),
                            "sha256": digest,
                            "tier": LAKE_TIER_COLD,
                            "granularity": GRANULARITY_DETAIL,
                        }
                    )
                    report.detail_paths.append(rel_path)
                    report.parquet_bytes_written += size

                entity_paths, _ = update_entity_cards(
                    root, chunk_rows, pa=pa, pq=pq
                )
                touched_entity_paths.update(entity_paths)
            cur.close()
            report.rows_by_schema[sid] = schema_rows
            if entries:
                detail_entries[sid] = entries
                report.batches_written += len(entries)
    finally:
        conn.close()

    if not detail_entries:
        return report

    report.entity_paths = sorted(touched_entity_paths)
    report.entity_files_updated = len(report.entity_paths)
    report.entity_cards = sum(
        int(pq.read_metadata(str(root / rel)).num_rows)
        for rel in report.entity_paths
        if (root / rel).is_file()
    )

    # ---- Stage 2: journal pending deletion, then atomically commit manifest ----
    pending_path = _pending_archive_path(root)
    pending_payload = {
        "format_version": 1,
        "created_at": ts.isoformat(),
        "batches": [
            {
                "schema_id": sid,
                "batch_id": entry["batch_id"],
                "path": entry["path"],
            }
            for sid, entries in sorted(detail_entries.items())
            for entry in entries
        ],
        "record_ids": record_ids,
    }
    _write_pending_archive(root, pending_payload)
    try:
        manifest = load_manifest(root)
        for sid, entries in sorted(detail_entries.items()):
            advance_watermark(manifest, sid, report.cutoff_by_schema[sid])
            for entry in entries:
                append_batch(manifest, sid, entry)
        save_manifest(root, manifest, now_iso=ts.isoformat())
    except BaseException:
        pending_path.unlink(missing_ok=True)
        raise
    report.manifest_updated = True

    # ---- Stage 3: delete ONLY exact archived record_ids from hot SQLite ----
    report.hot_rows_deleted += _delete_hot_record_ids(db_path, record_ids)
    pending_path.unlink(missing_ok=True)

    return report
