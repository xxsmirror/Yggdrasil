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

import json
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
) -> None:
    detail_files = _detail_batches_for(manifest, sid)
    if not detail_files:
        return
    rows: list[dict[str, Any]] = []
    for batch in detail_files:
        path = root / str(batch["path"])
        if path.is_file():
            rows.extend(_read_rows_from_table(pq.read_table(str(path))))
    if not rows:
        return

    by_year = _aggregate_monthly_rows(rows)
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
        times = [m["ts"] for m in rows if m["ts"].strftime("%Y") == year]
        upsert_rollup_entry(
            manifest,
            {
                "schema_id": sid,
                "path": target.relative_to(root).as_posix(),
                "rows": len(records),
                "min_extracted_at": min(times).isoformat() if times else None,
                "max_extracted_at": max(times).isoformat() if times else None,
                "sha256": digest,
                "tier": "rollup",
                "granularity": GRANULARITY_MONTHLY,
            },
        )
    if not dry_run:
        save_manifest(root, manifest, now_iso=ts.isoformat())
        report.manifest_updated = True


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
) -> None:
    warm_cutoff = ts - timedelta(days=warm_days)
    batches = _detail_batches_for(manifest, sid)
    # Load detail tables and partition rows into (eligible vs keep) per file.
    per_file: list[tuple[dict[str, Any], Path, Any, list[int], list[dict[str, Any]]]] = []
    all_eligible: list[dict[str, Any]] = []

    for batch in batches:
        path = root / str(batch["path"])
        if not path.is_file():
            continue
        tbl = pq.read_table(str(path))
        raw_rows = tbl.to_pylist()
        keep_indices: list[int] = []
        file_eligible: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_rows):
            dt = _to_utc(raw["extracted_at"])
            day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
            # Only downsample complete UTC days strictly older than warm_cutoff.
            if day_start + timedelta(days=1) <= warm_cutoff:
                file_eligible.append(_extract_row(raw))
            else:
                keep_indices.append(idx)
        if file_eligible:
            per_file.append((batch, path, tbl, keep_indices, file_eligible))
            all_eligible.extend(file_eligible)

    if not per_file:
        return

    by_year_new = _aggregate_daily_rows(all_eligible)
    new_bucket_count = sum(len(buckets) for buckets in by_year_new.values())

    if dry_run:
        report.daily_rollups_written = len(by_year_new)
        report.daily_rows = new_bucket_count
        report.detail_rows_pruned = len(all_eligible)
        for _, _path, tbl, keep_indices, _eligible in per_file:
            if len(keep_indices) == 0:
                report.detail_files_deleted += 1
            elif len(keep_indices) < tbl.num_rows:
                report.detail_files_rewritten += 1
        for year in sorted(by_year_new):
            report.rollup_paths.append(
                (
                    f"lake/rollups/schema_id={sid}/granularity=daily/"
                    f"year={year}.parquet"
                )
            )
        return

    # Stage 1: write and verify daily rollup Parquet files first.
    touched_years: dict[str, Path] = {}
    for year, new_buckets in sorted(by_year_new.items()):
        target = (
            lake_root(root)
            / "rollups"
            / f"schema_id={sid}"
            / f"granularity={GRANULARITY_DAILY}"
            / f"year={year}.parquet"
        )
        merged: dict[tuple[str, str | None, str, str], dict[str, Any]] = {}
        if target.is_file():
            for old in pq.read_table(str(target)).to_pylist():
                k = (old["site_id"], old["board"], old["entity_key"], old["day"])
                merged[k] = old
        merged.update(new_buckets)
        merged_rows = list(merged.values())
        table = _daily_rollup_table(merged_rows, pa)
        digest, size = write_parquet_atomic(target, table, pq=pq, expected_rows=len(merged_rows))

        # Aggregate verification: re-read committed rollup and confirm the
        # sample_count sum matches the detail rows being folded in.
        verify_table = pq.read_table(str(target))
        verify_rows = verify_table.to_pylist()
        for new_row in new_buckets.values():
            match = [
                r for r in verify_rows
                if r["site_id"] == new_row["site_id"]
                and r["board"] == new_row["board"]
                and r["entity_key"] == new_row["entity_key"]
                and r["day"] == new_row["day"]
            ]
            if len(match) != 1 or match[0]["sample_count"] != new_row["sample_count"]:
                raise RuntimeError(
                    f"Rollup verification failed for {target}: bucket {new_row} mismatch"
                )
        del verify_table

        report.daily_rollups_written += 1
        report.daily_rows += len(new_buckets)
        report.rollup_bytes_written += size
        rel_target = target.relative_to(root).as_posix()
        report.rollup_paths.append(rel_target)
        times = [m["ts"] for m in all_eligible if m["ts"].strftime("%Y") == year]
        upsert_rollup_entry(
            manifest,
            {
                "schema_id": sid,
                "path": rel_target,
                "rows": len(merged_rows),
                "min_extracted_at": min(times).isoformat() if times else None,
                "max_extracted_at": max(times).isoformat() if times else None,
                "sha256": digest,
                "tier": "rollup",
                "granularity": GRANULARITY_DAILY,
            },
        )
        touched_years[year] = target

    # Stage 2: detail pruning is allowed ONLY after rollups are verified.
    handled_batch_paths = {str(item[0]["path"]) for item in per_file}
    updated_batches: list[dict[str, Any]] = []
    for batch, path, tbl, keep_indices, file_eligible in per_file:
        if not keep_indices:
            path.unlink(missing_ok=True)
            report.detail_files_deleted += 1
            report.detail_rows_pruned += len(file_eligible)
            continue
        if len(keep_indices) < tbl.num_rows:
            new_tbl = tbl.take(pa.array(keep_indices, type=pa.int64()))
            digest, _ = write_parquet_atomic(
                path, new_tbl, pq=pq, expected_rows=len(keep_indices)
            )
            kept_times = sorted(
                _to_utc(r["extracted_at"])
                for r in new_tbl.select(["extracted_at"]).to_pylist()
            )
            batch = dict(batch)
            batch.update(
                {
                    "rows": len(keep_indices),
                    "sha256": digest,
                    "min_extracted_at": kept_times[0].isoformat() if kept_times else None,
                    "max_extracted_at": kept_times[-1].isoformat() if kept_times else None,
                }
            )
            report.detail_files_rewritten += 1
            report.detail_rows_pruned += len(file_eligible)
        updated_batches.append(batch)

    wm_entry = manifest["watermarks"].setdefault(
        sid, {"archived_before_utc": None, "batches": []}
    )
    wm_entry["batches"] = [
        b
        for b in wm_entry.get("batches", [])
        if str(b["path"]) not in handled_batch_paths
    ] + updated_batches
    save_manifest(root, manifest, now_iso=ts.isoformat())
    report.manifest_updated = True


def run_storage_rollup(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    schema_id: str | None = None,
) -> RollupReport:
    """Run cold rollup under the cross-process maintenance lock (unless ``dry_run``)."""
    root = Path(data_dir)
    guard = maintenance_lock(root) if not dry_run else nullcontext()
    with guard:
        return _run_storage_rollup_impl(
            root, policy, dry_run=dry_run, now=now, schema_id=schema_id
        )


def _run_storage_rollup_impl(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    schema_id: str | None = None,
) -> RollupReport:
    """Run tier-aware cold-layer rollups (monthly lossless / daily warm decay).

    Never numerically aggregates ``text_archive`` schemas. ``dry_run=True``
    previews counts without creating/modifying/deleting any file or manifest.
    """
    pa, pq = _require_pyarrow()
    root = Path(data_dir)
    pol = policy or StoragePolicy()
    ts = _to_utc(now)
    report = RollupReport(dry_run=dry_run)

    manifest = load_manifest(root)
    schema_ids = [schema_id] if schema_id is not None else _discover_schema_ids(root, manifest)

    for sid in schema_ids:
        ret_pol = pol.resolve(schema_id=sid)
        if ret_pol.name == POLICY_TEXT_ARCHIVE or ret_pol.cold_mode == "monthly_zstd_archive":
            report.skipped_schemas[sid] = "text_archive skipped (no numeric averaging on text)"
            continue
        if ret_pol.name == POLICY_HIGH_FREQ_DECAY or ret_pol.downsample_warm:
            warm_days = ret_pol.warm_days if ret_pol.warm_days is not None else 90
            _run_daily_decay_rollup(
                root, sid, warm_days, manifest, report, pa, pq, ts, dry_run
            )
            continue
        if ret_pol.name == POLICY_DAILY_LOSSLESS or ret_pol.monthly_summary:
            _run_monthly_rollup(root, sid, manifest, report, pa, pq, ts, dry_run)
            continue
        report.skipped_schemas[sid] = f"policy {ret_pol.name!r} has no rollup strategy"

    return report
