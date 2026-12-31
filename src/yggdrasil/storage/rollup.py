"""Multi-resolution cold-layer rollup (downsampling) engine.

Pure Python API (no Typer dependency): :func:`run_storage_rollup`.

Three lifecycle tiers (resolved via ``policy.resolve(schema_id=...)``):

* ``daily_lossless`` (e.g. ``ranking.item``): cold daily detail Parquet is kept
  untouched; monthly aggregates are rebuilt atomically into
  ``lake/rollups/schema_id=<sid>/granularity=monthly/year=<YYYY>.parquet``.
* ``high_freq_decay`` (e.g. ``ranking.intraday``, ``metric.tick``): detail rows
  belonging to complete UTC calendar days older than ``warm_days`` (default 90)
  are aggregated by ``(site_id, board, entity_key, day)`` into
  ``lake/rollups/schema_id=<sid>/granularity=daily/year=<YYYY>.parquet``.
  Only AFTER rollup Parquet is written and verified are the aggregated detail
  rows removed from cold detail Parquet files (and empty files unlinked), with
  ``manifest.json`` atomically updated last.
* ``text_archive``: skipped entirely — pure text is never numerically averaged.

``pyarrow`` is imported lazily inside functions ONLY.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from yggdrasil.storage.archiver import (
    _require_pyarrow,
    _to_float,
    _to_int,
    _to_utc,
    validate_schema_id,
    write_parquet_atomic,
)
from yggdrasil.storage.lock import maintenance_lock
from yggdrasil.storage.manifest import (
    lake_root,
    load_manifest,
    save_manifest,
    upsert_rollup_entry,
)
from yggdrasil.storage.policy import (
    POLICY_DAILY_LOSSLESS,
    POLICY_HIGH_FREQ_DECAY,
    POLICY_TEXT_ARCHIVE,
    StoragePolicy,
)

GRANULARITY_MONTHLY = "monthly"
GRANULARITY_DAILY = "daily"
DEFAULT_ROLLUP_BATCH_SIZE = 4096


def _monthly_rollup_schema(pa: Any) -> Any:
    return pa.schema(
        [
            pa.field("site_id", pa.string(), nullable=False),
            pa.field("board", pa.string()),
            pa.field("entity_key", pa.string(), nullable=False),
            pa.field("month", pa.string(), nullable=False),
            pa.field("min_rank", pa.int64()),
            pa.field("max_rank", pa.int64()),
            pa.field("avg_rank", pa.float64()),
            pa.field("min_metric", pa.float64()),
            pa.field("max_metric", pa.float64()),
            pa.field("avg_metric", pa.float64()),
            pa.field("first_metric", pa.float64()),
            pa.field("last_metric", pa.float64()),
            pa.field("days_seen", pa.int64(), nullable=False),
            pa.field("sample_count", pa.int64(), nullable=False),
        ]
    )


def _daily_rollup_schema(pa: Any) -> Any:
    return pa.schema(
        [
            pa.field("site_id", pa.string(), nullable=False),
            pa.field("board", pa.string()),
            pa.field("entity_key", pa.string(), nullable=False),
            pa.field("day", pa.string(), nullable=False),
            pa.field("min_metric", pa.float64()),
            pa.field("max_metric", pa.float64()),
            pa.field("avg_metric", pa.float64()),
            pa.field("first_metric", pa.float64()),
            pa.field("last_metric", pa.float64()),
            pa.field("sample_count", pa.int64(), nullable=False),
        ]
    )


def _row_metric(row: dict[str, Any]) -> float | None:
    if "metric_value" in row:
        val = _to_float(row.get("metric_value"))
        if val is not None:
            return val
    data_json = row.get("data_json")
    if data_json:
        data = json.loads(data_json)
        if isinstance(data, dict):
            val = _to_float(data.get("metric_value"))
            if val is not None:
                return val
            return _to_float(data.get("value"))
    return None


def _row_board(row: dict[str, Any]) -> str | None:
    if "board" in row and row.get("board") is not None:
        return str(row["board"])
    data_json = row.get("data_json")
    if data_json:
        data = json.loads(data_json)
        if isinstance(data, dict) and data.get("board") is not None:
            return str(data["board"])
    return None


def _row_rank(row: dict[str, Any]) -> int | None:
    if "rank" in row:
        return _to_int(row.get("rank"))
    return None


def _extract_row(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "record_id": str(r.get("record_id") or ""),
        "site_id": str(r["site_id"]),
        "entity_key": str(r["entity_key"]),
        "ts": _to_utc(r["extracted_at"]),
        "board": _row_board(r),
        "rank": _row_rank(r),
        "metric_value": _row_metric(r),
    }


def _read_rows_from_table(tbl: Any) -> list[dict[str, Any]]:
    return [_extract_row(r) for r in tbl.to_pylist()]


def _detail_batches_for(manifest: dict[str, Any], schema_id: str) -> list[dict[str, Any]]:
    entry = (manifest.get("watermarks") or {}).get(schema_id) or {}
    batches = entry.get("batches") or []
    return [
        b for b in batches
        if str(b.get("path", "")).startswith("lake/records/")
    ]


def _discover_schema_ids(root: Path, manifest: dict[str, Any]) -> list[str]:
    found: set[str] = set((manifest.get("watermarks") or {}).keys())
    for r in manifest.get("rollups") or []:
        if r.get("schema_id"):
            found.add(str(r["schema_id"]))
    records_dir = lake_root(root) / "records"
    if records_dir.is_dir():
        for child in records_dir.iterdir():
            if child.is_dir() and child.name.startswith("schema_id="):
                found.add(child.name.split("=", 1)[1])
    return sorted(found)


def _aggregate_monthly_rows(
    rows: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Group into ``(site_id, board, entity_key, month)`` monthly aggregates."""
    groups: dict[tuple[str, str | None, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        month = row["ts"].strftime("%Y-%m")
        key = (row["site_id"], row["board"], row["entity_key"], month)
        groups.setdefault(key, []).append(row)

    by_year: dict[str, list[dict[str, Any]]] = {}
    for (site_id, board, entity_key, month), members in sorted(
        groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "", kv[0][2], kv[0][3])
    ):
        ordered = sorted(members, key=lambda m: (m["ts"], m["record_id"]))
        ranks = [m["rank"] for m in ordered if m["rank"] is not None]
        metrics = [m["metric_value"] for m in ordered if m["metric_value"] is not None]
        days_seen = len({m["ts"].date() for m in ordered})
        rec = {
            "site_id": site_id,
            "board": board,
            "entity_key": entity_key,
            "month": month,
            "min_rank": min(ranks) if ranks else None,
            "max_rank": max(ranks) if ranks else None,
            "avg_rank": (sum(ranks) / len(ranks)) if ranks else None,
            "min_metric": min(metrics) if metrics else None,
            "max_metric": max(metrics) if metrics else None,
            "avg_metric": (sum(metrics) / len(metrics)) if metrics else None,
            "first_metric": metrics[0] if metrics else None,
            "last_metric": metrics[-1] if metrics else None,
            "days_seen": days_seen,
            "sample_count": len(ordered),
        }
        by_year.setdefault(month[:4], []).append(rec)
    return by_year


def _aggregate_daily_rows(
    rows: list[dict[str, Any]],
) -> dict[str, dict[tuple[str, str | None, str, str], dict[str, Any]]]:
    """Group into ``(site_id, board, entity_key, day)`` daily aggregates by year."""
    groups: dict[tuple[str, str | None, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        day = row["ts"].strftime("%Y-%m-%d")
        key = (row["site_id"], row["board"], row["entity_key"], day)
        groups.setdefault(key, []).append(row)

    by_year: dict[str, dict[tuple[str, str | None, str, str], dict[str, Any]]] = {}
    for key in sorted(groups, key=lambda k: (k[0], k[1] or "", k[2], k[3])):
        members = sorted(groups[key], key=lambda m: (m["ts"], m["record_id"]))
        metrics = [m["metric_value"] for m in members if m["metric_value"] is not None]
        site_id, board, entity_key, day = key
        rec = {
            "site_id": site_id,
            "board": board,
            "entity_key": entity_key,
            "day": day,
            "min_metric": min(metrics) if metrics else None,
            "max_metric": max(metrics) if metrics else None,
            "avg_metric": (sum(metrics) / len(metrics)) if metrics else None,
            "first_metric": metrics[0] if metrics else None,
            "last_metric": metrics[-1] if metrics else None,
            "sample_count": len(members),
        }
        by_year.setdefault(day[:4], {})[key] = rec
    return by_year


class _MonthlyAccumulator:
    """Incrementally aggregate detail rows into monthly buckets (chunk-safe)."""

    def __init__(self) -> None:
        self._groups: dict[tuple[str, str | None, str, str], dict[str, Any]] = {}
        self._year_bounds: dict[str, tuple[datetime, datetime]] = {}
        self.row_count = 0

    def add_row(self, row: dict[str, Any]) -> None:
        month = row["ts"].strftime("%Y-%m")
        key = (row["site_id"], row["board"], row["entity_key"], month)
        group = self._groups.get(key)
        if group is None:
            group = {
                "site_id": row["site_id"],
                "board": row["board"],
                "entity_key": row["entity_key"],
                "month": month,
                "min_rank": None,
                "max_rank": None,
                "rank_sum": 0.0,
                "rank_count": 0,
                "min_metric": None,
                "max_metric": None,
                "metric_sum": 0.0,
                "metric_count": 0,
                "first_key": None,
                "first_metric": None,
                "last_key": None,
                "last_metric": None,
                "days": set(),
                "sample_count": 0,
            }
            self._groups[key] = group
        group["sample_count"] += 1
        group["days"].add(row["ts"].date())
        rank = row["rank"]
        if rank is not None:
            group["min_rank"] = rank if group["min_rank"] is None else min(group["min_rank"], rank)
            group["max_rank"] = rank if group["max_rank"] is None else max(group["max_rank"], rank)
            group["rank_sum"] += rank
            group["rank_count"] += 1
        metric = row["metric_value"]
        if metric is not None:
            group["min_metric"] = (
                metric if group["min_metric"] is None else min(group["min_metric"], metric)
            )
            group["max_metric"] = (
                metric if group["max_metric"] is None else max(group["max_metric"], metric)
            )
            group["metric_sum"] += metric
            group["metric_count"] += 1
            order_key = (row["ts"], row["record_id"])
            if group["first_key"] is None or order_key < group["first_key"]:
                group["first_key"] = order_key
                group["first_metric"] = metric
            if group["last_key"] is None or order_key > group["last_key"]:
                group["last_key"] = order_key
                group["last_metric"] = metric
        self._bump_year(row["ts"].strftime("%Y"), row["ts"])
        self.row_count += 1

    def _bump_year(self, year: str, ts: datetime) -> None:
        bounds = self._year_bounds.get(year)
        if bounds is None:
            self._year_bounds[year] = (ts, ts)
        else:
            self._year_bounds[year] = (min(bounds[0], ts), max(bounds[1], ts))

    def finalize(self) -> dict[str, list[dict[str, Any]]]:
        by_year: dict[str, list[dict[str, Any]]] = {}
        for key in sorted(
            self._groups,
            key=lambda k: (k[0], k[1] or "", k[2], k[3]),
        ):
            group = self._groups[key]
            rec = {
                "site_id": group["site_id"],
                "board": group["board"],
                "entity_key": group["entity_key"],
                "month": group["month"],
                "min_rank": group["min_rank"],
                "max_rank": group["max_rank"],
                "avg_rank": (
                    group["rank_sum"] / group["rank_count"]
                    if group["rank_count"]
                    else None
                ),
                "min_metric": group["min_metric"],
                "max_metric": group["max_metric"],
                "avg_metric": (
                    group["metric_sum"] / group["metric_count"]
                    if group["metric_count"]
                    else None
                ),
                "first_metric": group["first_metric"],
                "last_metric": group["last_metric"],
                "days_seen": len(group["days"]),
                "sample_count": group["sample_count"],
            }
            by_year.setdefault(group["month"][:4], []).append(rec)
        return by_year

    def year_bounds(self) -> dict[str, tuple[datetime, datetime]]:
        return dict(self._year_bounds)


class _DailyAccumulator:
    """Incrementally aggregate detail rows into daily buckets (chunk-safe)."""

    def __init__(self) -> None:
        self._groups: dict[tuple[str, str | None, str, str], dict[str, Any]] = {}
        self._year_bounds: dict[str, tuple[datetime, datetime]] = {}
        self.row_count = 0

    def add_row(self, row: dict[str, Any]) -> None:
        day = row["ts"].strftime("%Y-%m-%d")
        key = (row["site_id"], row["board"], row["entity_key"], day)
        group = self._groups.get(key)
        if group is None:
            group = {
                "site_id": row["site_id"],
                "board": row["board"],
                "entity_key": row["entity_key"],
                "day": day,
                "min_metric": None,
                "max_metric": None,
                "metric_sum": 0.0,
                "metric_count": 0,
                "first_key": None,
                "first_metric": None,
                "last_key": None,
                "last_metric": None,
                "sample_count": 0,
            }
            self._groups[key] = group
        group["sample_count"] += 1
        metric = row["metric_value"]
        if metric is not None:
            group["min_metric"] = (
                metric if group["min_metric"] is None else min(group["min_metric"], metric)
            )
            group["max_metric"] = (
                metric if group["max_metric"] is None else max(group["max_metric"], metric)
            )
            group["metric_sum"] += metric
            group["metric_count"] += 1
            order_key = (row["ts"], row["record_id"])
            if group["first_key"] is None or order_key < group["first_key"]:
                group["first_key"] = order_key
                group["first_metric"] = metric
            if group["last_key"] is None or order_key > group["last_key"]:
                group["last_key"] = order_key
                group["last_metric"] = metric
        self._bump_year(day[:4], row["ts"])
        self.row_count += 1

    def _bump_year(self, year: str, ts: datetime) -> None:
        bounds = self._year_bounds.get(year)
        if bounds is None:
            self._year_bounds[year] = (ts, ts)
        else:
            self._year_bounds[year] = (min(bounds[0], ts), max(bounds[1], ts))

    def finalize(self) -> dict[str, dict[tuple[str, str | None, str, str], dict[str, Any]]]:
        by_year: dict[str, dict[tuple[str, str | None, str, str], dict[str, Any]]] = {}
        for key in sorted(
            self._groups,
            key=lambda k: (k[0], k[1] or "", k[2], k[3]),
        ):
            group = self._groups[key]
            rec = {
                "site_id": group["site_id"],
                "board": group["board"],
                "entity_key": group["entity_key"],
                "day": group["day"],
                "min_metric": group["min_metric"],
                "max_metric": group["max_metric"],
                "avg_metric": (
                    group["metric_sum"] / group["metric_count"]
                    if group["metric_count"]
                    else None
                ),
                "first_metric": group["first_metric"],
                "last_metric": group["last_metric"],
                "sample_count": group["sample_count"],
            }
            by_year.setdefault(group["day"][:4], {})[key] = rec
        return by_year

    def year_bounds(self) -> dict[str, tuple[datetime, datetime]]:
        return dict(self._year_bounds)


def _merge_daily_bucket(
    existing: dict[str, Any] | None, incoming: dict[str, Any]
) -> dict[str, Any]:
    """Accumulate an incoming daily bucket into an existing same-day bucket.

    Sample counts are summed, min/max take the envelope, averages are weighted
    by sample counts, and first/last keep the existing first / latest last
    non-null values so replaying or appending late rows never drops samples.
    """
    if existing is None:
        return dict(incoming)
    old_count = int(existing.get("sample_count") or 0)
    new_count = int(incoming.get("sample_count") or 0)
    total = old_count + new_count

    def _min(left: float | None, right: float | None) -> float | None:
        if left is None:
            return right
        if right is None:
            return left
        return min(left, right)

    def _max(left: float | None, right: float | None) -> float | None:
        if left is None:
            return right
        if right is None:
            return left
        return max(left, right)

    old_avg = existing.get("avg_metric")
    new_avg = incoming.get("avg_metric")
    if old_avg is None:
        merged_avg = new_avg
    elif new_avg is None:
        merged_avg = old_avg
    elif total > 0:
        merged_avg = (float(old_avg) * old_count + float(new_avg) * new_count) / total
    else:
        merged_avg = None

    first_metric = existing.get("first_metric")
    if first_metric is None:
        first_metric = incoming.get("first_metric")
    last_metric = incoming.get("last_metric")
    if last_metric is None:
        last_metric = existing.get("last_metric")

    return {
        "site_id": incoming["site_id"],
        "board": incoming["board"],
        "entity_key": incoming["entity_key"],
        "day": incoming["day"],
        "min_metric": _min(existing.get("min_metric"), incoming.get("min_metric")),
        "max_metric": _max(existing.get("max_metric"), incoming.get("max_metric")),
        "avg_metric": merged_avg,
        "first_metric": first_metric,
        "last_metric": last_metric,
        "sample_count": total,
    }


def _iter_detail_rows(
    paths: list[Path], pq: Any, batch_size: int
) -> Any:
    """Yield extracted detail rows from Parquet files in bounded batches."""
    step = max(1, int(batch_size))
    for path in paths:
        if not path.is_file():
            continue
        parquet_file = pq.ParquetFile(str(path))
        for batch in parquet_file.iter_batches(batch_size=step):
            for raw in batch.to_pylist():
                yield _extract_row(raw)
        del parquet_file


def _daily_rollup_table(records: list[dict[str, Any]], pa: Any) -> Any:
    ordered = sorted(
        records,
        key=lambda r: (r["site_id"], r["board"] or "", r["entity_key"], r["day"]),
    )
    fields = (
        "site_id", "board", "entity_key", "day",
        "min_metric", "max_metric", "avg_metric",
        "first_metric", "last_metric", "sample_count",
    )
    cols = {name: [r[name] for r in ordered] for name in fields}
    return pa.Table.from_pydict(cols, schema=_daily_rollup_schema(pa))


def _monthly_rollup_table(records: list[dict[str, Any]], pa: Any) -> Any:
    fields = (
        "site_id", "board", "entity_key", "month",
        "min_rank", "max_rank", "avg_rank",
        "min_metric", "max_metric", "avg_metric", "first_metric", "last_metric",
        "days_seen", "sample_count",
    )
    cols = {name: [r[name] for r in records] for name in fields}
    return pa.Table.from_pydict(cols, schema=_monthly_rollup_schema(pa))


@dataclass
class RollupReport:
    """Summary of a rollup run (or dry-run preview)."""

    dry_run: bool = False
    monthly_rollups_written: int = 0
    daily_rollups_written: int = 0
    monthly_rows: int = 0
    daily_rows: int = 0
    detail_files_deleted: int = 0
    detail_files_rewritten: int = 0
    detail_rows_pruned: int = 0
    rollup_bytes_written: int = 0
    rollup_paths: list[str] = field(default_factory=list)
    skipped_schemas: dict[str, str] = field(default_factory=dict)
    manifest_updated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_monthly_rollup(
    root: Path,
    sid: str,
    manifest: dict[str, Any],
    report: RollupReport,
    pa: Any,
    pq: Any,
    ts: datetime,
    dry_run: bool,
    batch_size: int = DEFAULT_ROLLUP_BATCH_SIZE,
) -> None:
    validate_schema_id(sid)
    detail_files = _detail_batches_for(manifest, sid)
    if not detail_files:
        return
    paths = [root / str(batch["path"]) for batch in detail_files]
    accumulator = _MonthlyAccumulator()
    for row in _iter_detail_rows(paths, pq, batch_size):
        accumulator.add_row(row)
    if accumulator.row_count == 0:
        return

    by_year = accumulator.finalize()
    bounds = accumulator.year_bounds()
    for year, records in sorted(by_year.items()):
        target = (
            lake_root(root)
            / "rollups"
            / f"schema_id={sid}"
            / f"granularity={GRANULARITY_MONTHLY}"
            / f"year={year}.parquet"
        )
        report.monthly_rollups_written += 1
        report.monthly_rows += len(records)
        report.rollup_paths.append(target.relative_to(root).as_posix())
        if dry_run:
            continue
        table = _monthly_rollup_table(records, pa)
        digest, size = write_parquet_atomic(target, table, pq=pq, expected_rows=len(records))
        report.rollup_bytes_written += size
        year_min, year_max = bounds.get(year, (ts, ts))
        upsert_rollup_entry(
            manifest,
            {
                "schema_id": sid,
                "path": target.relative_to(root).as_posix(),
                "rows": len(records),
                "min_extracted_at": year_min.isoformat(),
                "max_extracted_at": year_max.isoformat(),
                "sha256": digest,
                "tier": "rollup",
                "granularity": GRANULARITY_MONTHLY,
            },
        )
    if not dry_run:
        save_manifest(root, manifest, now_iso=ts.isoformat())
        report.manifest_updated = True


def _backup_file(path: Path) -> Path | None:
    if not path.is_file():
        return None
    backup = path.with_name(path.name + ".bak")
    shutil.copyfile(path, backup)
    return backup


def _restore_rollup_backups(backups: dict[Path, Path | None]) -> None:
    for target, backup in backups.items():
        try:
            if backup is None:
                target.unlink(missing_ok=True)
            elif backup.is_file():
                os.replace(backup, target)
        except OSError:
            pass


def _cleanup_rollup_backups(backups: dict[Path, Path | None]) -> None:
    for backup in backups.values():
        if backup is not None:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                pass


def _run_daily_decay_rollup(
    root: Path,
    sid: str,
    warm_days: int,
    manifest: dict[str, Any],
    report: RollupReport,
    pa: Any,
    pq: Any,
    ts: datetime,
    dry_run: bool,
    batch_size: int = DEFAULT_ROLLUP_BATCH_SIZE,
) -> None:
    validate_schema_id(sid)
    warm_cutoff = ts - timedelta(days=warm_days)
    batches = _detail_batches_for(manifest, sid)
    step = max(1, int(batch_size))
    accumulator = _DailyAccumulator()
    file_plans: list[dict[str, Any]] = []
    total_eligible = 0

    for batch in batches:
        path = root / str(batch["path"])
        if not path.is_file():
            continue
        parquet_file = pq.ParquetFile(str(path))
        schema = parquet_file.schema_arrow
        keep_rows: list[dict[str, Any]] = []
        eligible_count = 0
        total_rows = 0
        for raw_batch in parquet_file.iter_batches(batch_size=step):
            for raw in raw_batch.to_pylist():
                total_rows += 1
                dt = _to_utc(raw["extracted_at"])
                day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
                # Only downsample complete UTC days strictly older than warm_cutoff.
                if day_start + timedelta(days=1) <= warm_cutoff:
                    accumulator.add_row(_extract_row(raw))
                    eligible_count += 1
                else:
                    keep_rows.append(raw)
        # Release the Parquet reader handle so Windows allows deleting the old
        # detail file in Stage 3 after the manifest commit.
        del parquet_file
        if eligible_count > 0:
            file_plans.append(
                {
                    "batch": dict(batch),
                    "path": path,
                    "schema": schema,
                    "total_rows": total_rows,
                    "keep_rows": keep_rows,
                    "eligible_count": eligible_count,
                }
            )
            total_eligible += eligible_count

    if not file_plans:
        return

    by_year_new = accumulator.finalize()
    year_bounds = accumulator.year_bounds()
    new_bucket_count = sum(len(buckets) for buckets in by_year_new.values())

    if dry_run:
        report.daily_rollups_written = len(by_year_new)
        report.daily_rows = new_bucket_count
        report.detail_rows_pruned = total_eligible
        for plan in file_plans:
            if len(plan["keep_rows"]) == 0:
                report.detail_files_deleted += 1
            elif len(plan["keep_rows"]) < plan["total_rows"]:
                report.detail_files_rewritten += 1
        for year in sorted(by_year_new):
            report.rollup_paths.append(
                (
                    f"lake/rollups/schema_id={sid}/granularity=daily/"
                    f"year={year}.parquet"
                )
            )
        return

    rollup_backups: dict[Path, Path | None] = {}
    new_detail_files: list[Path] = []
    try:
        # Stage 1a: write pruned detail Parquet to NEW paths (old files untouched).
        new_entries_by_old_path: dict[str, dict[str, Any] | None] = {}
        for plan in file_plans:
            batch = plan["batch"]
            old_rel = str(batch["path"])
            old_path = plan["path"]
            keep_rows = plan["keep_rows"]
            if not keep_rows:
                new_entries_by_old_path[old_rel] = None
                report.detail_files_deleted += 1
                report.detail_rows_pruned += plan["eligible_count"]
                continue
            keep_ids = [str(r.get("record_id") or "") for r in keep_rows]
            suffix = hashlib.sha256(
                "\n".join(sorted(keep_ids)).encode("utf-8")
            ).hexdigest()[:12]
            new_path = old_path.with_name(
                f"{old_path.stem}-pruned-{suffix}.parquet"
            )
            new_table = pa.Table.from_pylist(keep_rows, schema=plan["schema"])
            digest, _ = write_parquet_atomic(
                new_path, new_table, pq=pq, expected_rows=len(keep_rows)
            )
            new_detail_files.append(new_path)
            kept_times = sorted(_to_utc(r["extracted_at"]) for r in keep_rows)
            new_batch = dict(batch)
            new_batch.update(
                {
                    "path": new_path.relative_to(root).as_posix(),
                    "rows": len(keep_rows),
                    "sha256": digest,
                    "min_extracted_at": kept_times[0].isoformat() if kept_times else None,
                    "max_extracted_at": kept_times[-1].isoformat() if kept_times else None,
                }
            )
            new_entries_by_old_path[old_rel] = new_batch
            report.detail_files_rewritten += 1
            report.detail_rows_pruned += plan["eligible_count"]

        # Stage 1b: write merged daily rollup Parquet files first.
        for year, new_buckets in sorted(by_year_new.items()):
            target = (
                lake_root(root)
                / "rollups"
                / f"schema_id={sid}"
                / f"granularity={GRANULARITY_DAILY}"
                / f"year={year}.parquet"
            )
            rollup_backups[target] = _backup_file(target)
            merged: dict[tuple[str, str | None, str, str], dict[str, Any]] = {}
            if target.is_file():
                for old in pq.read_table(str(target)).to_pylist():
                    k = (old["site_id"], old["board"], old["entity_key"], old["day"])
                    merged[k] = old
            for k, new_bucket in new_buckets.items():
                merged[k] = _merge_daily_bucket(merged.get(k), new_bucket)
            merged_rows = list(merged.values())
            table = _daily_rollup_table(merged_rows, pa)
            digest, size = write_parquet_atomic(
                target, table, pq=pq, expected_rows=len(merged_rows)
            )

            # Verify every merged bucket's sample_count read back exactly.
            verify_rows = pq.read_table(str(target)).to_pylist()
            verify_index = {
                (r["site_id"], r["board"], r["entity_key"], r["day"]): r
                for r in verify_rows
            }
            for k, expected in merged.items():
                actual = verify_index.get(k)
                if actual is None or int(actual["sample_count"]) != int(
                    expected["sample_count"]
                ):
                    raise RuntimeError(
                        f"Rollup verification failed for {target}: "
                        f"bucket {expected} mismatch"
                    )

            report.daily_rollups_written += 1
            report.daily_rows += len(new_buckets)
            report.rollup_bytes_written += size
            rel_target = target.relative_to(root).as_posix()
            report.rollup_paths.append(rel_target)
            bounds = year_bounds.get(year)
            upsert_rollup_entry(
                manifest,
                {
                    "schema_id": sid,
                    "path": rel_target,
                    "rows": len(merged_rows),
                    "min_extracted_at": bounds[0].isoformat() if bounds else None,
                    "max_extracted_at": bounds[1].isoformat() if bounds else None,
                    "sha256": digest,
                    "tier": "rollup",
                    "granularity": GRANULARITY_DAILY,
                },
            )

        # Stage 2: atomically save manifest (rollups + pruned detail batches).
        wm_entry = manifest["watermarks"].setdefault(
            sid, {"archived_before_utc": None, "batches": []}
        )
        updated_batches: list[dict[str, Any]] = []
        for batch in wm_entry.get("batches", []):
            rel = str(batch["path"])
            if rel in new_entries_by_old_path:
                replacement = new_entries_by_old_path[rel]
                if replacement is not None:
                    updated_batches.append(replacement)
                continue
            updated_batches.append(batch)
        wm_entry["batches"] = updated_batches
        save_manifest(root, manifest, now_iso=ts.isoformat())
        report.manifest_updated = True
    except BaseException:
        _restore_rollup_backups(rollup_backups)
        for new_path in new_detail_files:
            try:
                new_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    else:
        _cleanup_rollup_backups(rollup_backups)

    # Stage 3: ONLY after manifest commit delete the old detail files.
    for plan in file_plans:
        plan["path"].unlink(missing_ok=True)


def run_storage_rollup(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    schema_id: str | None = None,
    batch_size: int = DEFAULT_ROLLUP_BATCH_SIZE,
) -> RollupReport:
    """Run cold rollup under the cross-process maintenance lock (unless ``dry_run``)."""
    root = Path(data_dir)
    guard = maintenance_lock(root) if not dry_run else nullcontext()
    with guard:
        return _run_storage_rollup_impl(
            root,
            policy,
            dry_run=dry_run,
            now=now,
            schema_id=schema_id,
            batch_size=batch_size,
        )


def _run_storage_rollup_impl(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    schema_id: str | None = None,
    batch_size: int = DEFAULT_ROLLUP_BATCH_SIZE,
) -> RollupReport:
    """Run tier-aware cold-layer rollups (monthly lossless / daily warm decay).

    Never numerically aggregates ``text_archive`` schemas. ``dry_run=True``
    previews counts without creating/modifying/deleting any file or manifest.
    Detail Parquet files are read in ``batch_size`` row batches so memory stays
    bounded for large cold layers.
    """
    pa, pq = _require_pyarrow()
    root = Path(data_dir)
    pol = policy or StoragePolicy()
    ts = _to_utc(now)
    report = RollupReport(dry_run=dry_run)

    manifest = load_manifest(root)
    if schema_id is not None:
        schema_ids = [validate_schema_id(schema_id)]
    else:
        schema_ids = [
            validate_schema_id(sid) for sid in _discover_schema_ids(root, manifest)
        ]

    for sid in schema_ids:
        ret_pol = pol.resolve(schema_id=sid)
        if ret_pol.name == POLICY_TEXT_ARCHIVE or ret_pol.cold_mode == "monthly_zstd_archive":
            report.skipped_schemas[sid] = "text_archive skipped (no numeric averaging on text)"
            continue
        if ret_pol.name == POLICY_HIGH_FREQ_DECAY or ret_pol.downsample_warm:
            warm_days = ret_pol.warm_days if ret_pol.warm_days is not None else 90
            _run_daily_decay_rollup(
                root, sid, warm_days, manifest, report, pa, pq, ts, dry_run, batch_size
            )
            continue
        if ret_pol.name == POLICY_DAILY_LOSSLESS or ret_pol.monthly_summary:
            _run_monthly_rollup(
                root, sid, manifest, report, pa, pq, ts, dry_run, batch_size
            )
            continue
        report.skipped_schemas[sid] = f"policy {ret_pol.name!r} has no rollup strategy"

    return report
