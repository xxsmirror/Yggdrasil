"""Hand-calculated golden tests and lifecycle tests for cold-layer rollups."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from yggdrasil.contracts.record import Record
from yggdrasil.storage.archiver import run_storage_archive
from yggdrasil.storage.manifest import load_manifest, manifest_path
from yggdrasil.storage.policy import StoragePolicy
from yggdrasil.storage.record_store import RecordStore
from yggdrasil.storage.rollup import run_storage_rollup

pq = pytest.importorskip("pyarrow.parquet")

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def _save_many(data_dir: Path, items: list[tuple[str, str, str, datetime, dict]]) -> None:
    store = RecordStore(data_dir / "records.db")
    try:
        for rid, sid, ekey, dt, data in items:
            store.save(
                Record(
                    record_id=rid,
                    site_id="s1",
                    task_id=f"t-{rid}",
                    schema_id=sid,
                    schema_version="1.0",
                    entity_key=ekey,
                    content_hash=hashlib.sha256(f"ch-{rid}".encode()).hexdigest(),
                    data=data,
                    extracted_at=dt,
                )
            )
    finally:
        store.close()


def _find_row(rows: list[dict], **match: object) -> dict:
    found = [
        r for r in rows
        if all(r.get(k) == v for k, v in match.items())
    ]
    assert len(found) == 1, f"expected exactly 1 row matching {match}, got {len(found)}"
    return found[0]


def test_monthly_rollup_hand_calculated_golden(tmp_path: Path) -> None:
    items = [
        # Month 2026-08 for e1: single point -> identity aggregates.
        ("r_aug", "ranking.item", "e1", datetime(2026, 8, 20, 10, tzinfo=UTC),
         {"board": "b1", "rank": 7, "metric_value": 100.0}),
        # Month 2026-09 for e1: 4 rows across 3 days, one metric=None on a seen day.
        ("r_s1", "ranking.item", "e1", datetime(2026, 9, 10, 10, tzinfo=UTC),
         {"board": "b1", "rank": 1, "metric_value": 90.0}),
        ("r_s2", "ranking.item", "e1", datetime(2026, 9, 10, 12, tzinfo=UTC),
         {"board": "b1", "rank": 3, "metric_value": 80.0}),
        ("r_s3", "ranking.item", "e1", datetime(2026, 9, 11, 8, tzinfo=UTC),
         {"board": "b1", "rank": 2, "metric_value": None}),
        ("r_s4", "ranking.item", "e1", datetime(2026, 9, 15, 9, tzinfo=UTC),
         {"board": "b1", "rank": 5, "metric_value": 50.0}),
        # Month 2026-10 for e1: one valid point + one all-None rank/metric row.
        ("r_o1", "ranking.item", "e1", datetime(2026, 10, 2, 9, tzinfo=UTC),
         {"board": "b1", "rank": 4, "metric_value": 60.0}),
        ("r_o2", "ranking.item", "e1", datetime(2026, 10, 5, 9, tzinfo=UTC),
         {"board": "b1", "rank": None, "metric_value": None}),
        # Separate entity e2 in same month must not mix into e1.
        ("r_e2", "ranking.item", "e2", datetime(2026, 9, 12, 9, tzinfo=UTC),
         {"board": "b1", "rank": 2, "metric_value": 10.0}),
    ]
    _save_many(tmp_path, items)
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW, older_than_days=0)

    manifest_before = manifest_path(tmp_path).read_bytes()
    detail_hashes_before = sorted(
        p.relative_to(tmp_path).as_posix() + ":" + hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (tmp_path / "lake/records").rglob("*.parquet")
    )

    # Dry-run preview: zero files or manifest changed.
    dry = run_storage_rollup(tmp_path, StoragePolicy(), dry_run=True, now=NOW)
    assert dry.dry_run is True and dry.monthly_rollups_written == 1 and dry.monthly_rows == 4
    assert not (tmp_path / "lake/rollups").exists()
    assert manifest_path(tmp_path).read_bytes() == manifest_before

    report = run_storage_rollup(tmp_path, StoragePolicy(), now=NOW)
    assert report.monthly_rollups_written == 1 and report.monthly_rows == 4
    assert report.detail_rows_pruned == 0

    target = tmp_path / "lake/rollups/schema_id=ranking.item/granularity=monthly/year=2026.parquet"
    assert target.is_file()
    rows = pq.read_table(str(target)).to_pylist()

    # Hand-calculated September for e1:
    # ranks=[1,3,2,5] -> min 1, max 5, avg 11/4=2.75
    # non-null metrics=[90,80,50] -> min 50, max 90, avg 220/3, first 90, last 50
    # days_seen={09-10, 09-11, 09-15}=3, sample_count=4
    sep = _find_row(rows, entity_key="e1", month="2026-09")
    assert sep["board"] == "b1"
    assert sep["min_rank"] == 1 and sep["max_rank"] == 5 and sep["avg_rank"] == 2.75
    assert sep["min_metric"] == 50.0 and sep["max_metric"] == 90.0
    assert sep["avg_metric"] == pytest.approx(220.0 / 3.0)
    assert sep["first_metric"] == 90.0 and sep["last_metric"] == 50.0
    assert sep["days_seen"] == 3 and sep["sample_count"] == 4

    aug = _find_row(rows, entity_key="e1", month="2026-08")
    assert (aug["min_rank"], aug["max_rank"], aug["avg_rank"]) == (7, 7, 7.0)
    assert (aug["min_metric"], aug["max_metric"], aug["avg_metric"]) == (100.0, 100.0, 100.0)
    assert aug["first_metric"] == 100.0 and aug["last_metric"] == 100.0
    assert aug["days_seen"] == 1 and aug["sample_count"] == 1

    # October: rank None ignored in rank stats; None metric on Oct 5 ignored by first/last, days_seen=2.
    oct_row = _find_row(rows, entity_key="e1", month="2026-10")
    assert (oct_row["min_rank"], oct_row["max_rank"], oct_row["avg_rank"]) == (4, 4, 4.0)
    assert oct_row["min_metric"] == 60.0 and oct_row["max_metric"] == 60.0
    assert oct_row["avg_metric"] == 60.0
    assert oct_row["first_metric"] == 60.0 and oct_row["last_metric"] == 60.0
    assert oct_row["days_seen"] == 2 and oct_row["sample_count"] == 2

    e2_row = _find_row(rows, entity_key="e2", month="2026-09")
    assert e2_row["min_metric"] == 10.0 and e2_row["sample_count"] == 1

    # daily_lossless detail Parquet and manifest detail batches must be untouched.
    detail_hashes_after = sorted(
        p.relative_to(tmp_path).as_posix() + ":" + hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (tmp_path / "lake/records").rglob("*.parquet")
    )
    assert detail_hashes_before == detail_hashes_after
    manifest_after = load_manifest(tmp_path)
    batches_before = json.loads(manifest_before)["watermarks"]["ranking.item"]["batches"]
    assert manifest_after["watermarks"]["ranking.item"]["batches"] == batches_before
    assert len(manifest_after["rollups"]) == 1
    assert manifest_after["rollups"][0]["granularity"] == "monthly"


def test_high_freq_decay_rollup_prunes_expired_detail_only(tmp_path: Path) -> None:
    items = [
        # Old (>90d) complete days -> aggregated into daily rollups and pruned from detail.
        ("old_a", "ranking.intraday", "x", datetime(2026, 9, 1, 1, tzinfo=UTC),
         {"board": "b1", "rank": 5, "metric_value": 10.0}),
        ("old_b", "ranking.intraday", "x", datetime(2026, 9, 1, 13, tzinfo=UTC),
         {"board": "b1", "rank": 1, "metric_value": 20.0}),
        ("old_c", "ranking.intraday", "x", datetime(2026, 8, 15, 5, tzinfo=UTC),
         {"board": "b1", "rank": 3, "metric_value": None}),
        # Straddling day 2026-09-28 (< warm_cutoff 12:00 but day not complete): kept in detail.
        ("straddle", "ranking.intraday", "x", datetime(2026, 9, 28, 5, tzinfo=UTC),
         {"board": "b1", "rank": 4, "metric_value": 55.0}),
        # Warm (<90d, >14d) detail: archived into cold detail but NOT downsampled.
        ("warm_keep", "ranking.intraday", "x", datetime(2026, 11, 1, 5, tzinfo=UTC),
         {"board": "b1", "rank": 2, "metric_value": 77.0}),
        # Hot (<14d): never archived, stays in SQLite records.
        ("hot_keep", "ranking.intraday", "x", datetime(2026, 12, 26, 5, tzinfo=UTC),
         {"board": "b1", "rank": 1, "metric_value": 99.0}),
    ]
    _save_many(tmp_path, items)

    arch = run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    assert arch.rows_archived == 5 and arch.hot_rows_deleted == 5

    # Dry-run must not touch detail files, rollups or manifest.
    manifest_before = manifest_path(tmp_path).read_bytes()
    dry = run_storage_rollup(tmp_path, StoragePolicy(), dry_run=True, now=NOW)
    assert dry.dry_run and dry.detail_rows_pruned == 3
    assert not (tmp_path / "lake/rollups").exists()
    assert manifest_path(tmp_path).read_bytes() == manifest_before

    report = run_storage_rollup(tmp_path, StoragePolicy(), now=NOW)
    assert report.detail_rows_pruned == 3
    assert report.daily_rollups_written == 1 and report.daily_rows == 2  # 2 buckets in year=2026
    assert report.detail_files_deleted == 1     # month 2026-08 emptied -> file unlinked
    assert report.detail_files_rewritten == 1   # month 2026-09 keeps straddle row

    rollup_path = (
        tmp_path / "lake/rollups/schema_id=ranking.intraday/granularity=daily/year=2026.parquet"
    )
    rrows = pq.read_table(str(rollup_path)).to_pylist()
    sep1 = _find_row(rrows, day="2026-09-01", entity_key="x")
    assert (sep1["min_metric"], sep1["max_metric"], sep1["avg_metric"]) == (10.0, 20.0, 15.0)
    assert sep1["first_metric"] == 10.0 and sep1["last_metric"] == 20.0
    assert sep1["sample_count"] == 2

    aug15 = _find_row(rrows, day="2026-08-15", entity_key="x")
    assert all(
        aug15[k] is None
        for k in ("min_metric", "max_metric", "avg_metric", "first_metric", "last_metric")
    )
    assert aug15["sample_count"] == 1

    # Remaining cold detail in manifest contains only straddle + warm_keep.
    manifest_after = load_manifest(tmp_path)
    batches = manifest_after["watermarks"]["ranking.intraday"]["batches"]
    detail_rows = []
    for b in batches:
        p = tmp_path / b["path"]
        assert p.is_file()
        t = pq.read_table(str(p))
        assert t.num_rows == b["rows"]
        assert hashlib.sha256(p.read_bytes()).hexdigest() == b["sha256"]
        detail_rows.extend(t.to_pylist())
    assert {r["record_id"] for r in detail_rows} == {"straddle", "warm_keep"}
    # Old 2026-08 detail parquet unlinked from disk.
    assert not list((tmp_path / "lake/records/schema_id=ranking.intraday/year=2026/month=08").glob("*.parquet"))

    # Hot SQLite row and entity_latest anchor untouched.
    check = RecordStore(tmp_path / "records.db")
    try:
        left = [r["record_id"] for r in check._conn.execute("SELECT record_id FROM records").fetchall()]
        assert left == ["hot_keep"]
        assert check.get_entity_latest("s1", "ranking.intraday", "x") is not None
    finally:
        check.close()
    assert any(r["granularity"] == "daily" for r in manifest_after["rollups"])


def test_metric_tick_rollup_reads_data_json_metric_value(tmp_path: Path) -> None:
    _save_many(
        tmp_path,
        [
            ("m1", "metric.tick", "cpu", datetime(2026, 5, 1, 1, tzinfo=UTC), {"metric_value": 3.5}),
            ("m2", "metric.tick", "cpu", datetime(2026, 5, 1, 2, tzinfo=UTC), {"metric_value": 4.5}),
        ],
    )
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    report = run_storage_rollup(tmp_path, StoragePolicy(), now=NOW)
    assert report.daily_rows == 1
    path = tmp_path / "lake/rollups/schema_id=metric.tick/granularity=daily/year=2026.parquet"
    row = pq.read_table(str(path)).to_pylist()[0]
    assert row["min_metric"] == 3.5 and row["max_metric"] == 4.5 and row["avg_metric"] == 4.0
    assert row["first_metric"] == 3.5 and row["last_metric"] == 4.5 and row["sample_count"] == 2


def test_text_archive_rollup_skips_numeric_aggregation(tmp_path: Path) -> None:
    _save_many(
        tmp_path,
        [
            ("c1", "comment.item", "comment1", datetime(2026, 1, 1, tzinfo=UTC),
             {"title": "文本标题", "summary": "纯文本评论内容", "score": 100}),
        ],
    )
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    before_files = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes()
        for p in (tmp_path / "lake").rglob("*") if p.is_file()
    }
    report = run_storage_rollup(tmp_path, StoragePolicy(), now=NOW)
    assert "comment.item" in report.skipped_schemas
    assert "text_archive" in report.skipped_schemas["comment.item"]
    assert not (tmp_path / "lake/rollups").exists()
    after_files = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes()
        for p in (tmp_path / "lake").rglob("*") if p.is_file()
    }
    assert before_files == after_files


def test_rollup_rejects_unsafe_schema_id(tmp_path: Path) -> None:
    for bad in ("../evil", "a/b", "a\\b", "", "..", "ranking.item/../evil"):
        with pytest.raises(ValueError, match="Unsafe schema_id"):
            run_storage_rollup(tmp_path, StoragePolicy(), now=NOW, schema_id=bad)
    assert not (tmp_path / "lake").exists()


def test_daily_rollup_manifest_failure_rolls_back_and_keeps_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yggdrasil.storage.rollup as rollup_mod

    _save_many(
        tmp_path,
        [
            ("old_a", "ranking.intraday", "x", datetime(2026, 9, 1, 1, tzinfo=UTC),
             {"board": "b1", "rank": 5, "metric_value": 10.0}),
            ("old_b", "ranking.intraday", "x", datetime(2026, 9, 1, 13, tzinfo=UTC),
             {"board": "b1", "rank": 1, "metric_value": 20.0}),
        ],
    )
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    manifest_before = manifest_path(tmp_path).read_bytes()
    detail_before = sorted((tmp_path / "lake/records").rglob("*.parquet"))
    assert detail_before

    original_save = rollup_mod.save_manifest

    def _failing_save(*args, **kwargs):
        raise RuntimeError("simulated manifest save failure")

    monkeypatch.setattr(rollup_mod, "save_manifest", _failing_save)
    with pytest.raises(RuntimeError, match="simulated manifest save failure"):
        run_storage_rollup(tmp_path, StoragePolicy(), now=NOW)

    # Old detail files untouched, manifest byte-identical, no partial rollup files.
    assert sorted((tmp_path / "lake/records").rglob("*.parquet")) == detail_before
    assert manifest_path(tmp_path).read_bytes() == manifest_before
    rollup_dir = tmp_path / "lake/rollups"
    assert not list(rollup_dir.rglob("*.parquet")) if rollup_dir.is_dir() else True
    assert not list((tmp_path / "lake").rglob("*.bak"))

    # Retry succeeds cleanly (no double counting from the rolled-back attempt).
    monkeypatch.setattr(rollup_mod, "save_manifest", original_save)
    report = run_storage_rollup(tmp_path, StoragePolicy(), now=NOW)
    assert report.daily_rows == 1
    path = tmp_path / "lake/rollups/schema_id=ranking.intraday/granularity=daily/year=2026.parquet"
    row = pq.read_table(str(path)).to_pylist()[0]
    assert row["sample_count"] == 2
    assert row["min_metric"] == 10.0 and row["max_metric"] == 20.0
    assert row["avg_metric"] == 15.0
    assert list((tmp_path / "lake/records").rglob("*.parquet")) == []


def test_daily_rollup_accumulates_same_day_buckets(tmp_path: Path) -> None:
    _save_many(
        tmp_path,
        [
            ("d1", "ranking.intraday", "x", datetime(2026, 9, 1, 1, tzinfo=UTC),
             {"board": "b1", "rank": 5, "metric_value": 10.0}),
            ("d2", "ranking.intraday", "x", datetime(2026, 9, 1, 13, tzinfo=UTC),
             {"board": "b1", "rank": 1, "metric_value": 20.0}),
        ],
    )
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    run_storage_rollup(tmp_path, StoragePolicy(), now=NOW, batch_size=1)
    path = tmp_path / "lake/rollups/schema_id=ranking.intraday/granularity=daily/year=2026.parquet"
    first = pq.read_table(str(path)).to_pylist()
    assert len(first) == 1
    assert first[0]["sample_count"] == 2 and first[0]["avg_metric"] == 15.0

    # A late-arriving row for the SAME day must accumulate, not overwrite.
    _save_many(
        tmp_path,
        [
            ("d3", "ranking.intraday", "x", datetime(2026, 9, 1, 15, tzinfo=UTC),
             {"board": "b1", "rank": 2, "metric_value": 30.0}),
        ],
    )
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    report = run_storage_rollup(tmp_path, StoragePolicy(), now=NOW, batch_size=1)
    assert report.daily_rows == 1
    rows = pq.read_table(str(path)).to_pylist()
    assert len(rows) == 1
    row = rows[0]
    assert row["sample_count"] == 3
    assert row["min_metric"] == 10.0 and row["max_metric"] == 30.0
    assert row["avg_metric"] == pytest.approx(20.0)
    assert row["first_metric"] == 10.0 and row["last_metric"] == 30.0


def test_monthly_rollup_streams_small_batches_to_same_golden(tmp_path: Path) -> None:
    _save_many(
        tmp_path,
        [
            ("m_aug", "ranking.item", "e1", datetime(2026, 8, 20, 10, tzinfo=UTC),
             {"board": "b1", "rank": 7, "metric_value": 100.0}),
            ("m_s1", "ranking.item", "e1", datetime(2026, 9, 10, 10, tzinfo=UTC),
             {"board": "b1", "rank": 1, "metric_value": 90.0}),
            ("m_s2", "ranking.item", "e1", datetime(2026, 9, 10, 12, tzinfo=UTC),
             {"board": "b1", "rank": 3, "metric_value": 80.0}),
            ("m_s3", "ranking.item", "e1", datetime(2026, 9, 11, 8, tzinfo=UTC),
             {"board": "b1", "rank": 2, "metric_value": None}),
            ("m_s4", "ranking.item", "e1", datetime(2026, 9, 15, 9, tzinfo=UTC),
             {"board": "b1", "rank": 5, "metric_value": 50.0}),
        ],
    )
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW, batch_size=2)
    report = run_storage_rollup(tmp_path, StoragePolicy(), now=NOW, batch_size=1)
    assert report.monthly_rollups_written == 1
    assert report.monthly_rows == 2
    sep_path = tmp_path / "lake/rollups/schema_id=ranking.item/granularity=monthly/year=2026.parquet"
    rows = pq.read_table(str(sep_path)).to_pylist()
    sep = _find_row(rows, entity_key="e1", month="2026-09")
    assert sep["min_rank"] == 1 and sep["max_rank"] == 5
    assert sep["avg_rank"] == pytest.approx(2.75)
    assert sep["min_metric"] == 50.0 and sep["max_metric"] == 90.0
    assert sep["avg_metric"] == pytest.approx(220.0 / 3.0)
    assert sep["first_metric"] == 90.0 and sep["last_metric"] == 50.0
    assert sep["days_seen"] == 3 and sep["sample_count"] == 4
