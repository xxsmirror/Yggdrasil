"""Tests for storage policy defaults/overrides and stats/GC engine."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from yggdrasil.contracts.event import Event
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.gc import collect_storage_stats, run_storage_gc
from yggdrasil.storage.policy import (
    MinSignalFilterConfig,
    RetentionPolicy,
    StoragePolicy,
)
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)


def _record(record_id: str, site_id: str, schema_id: str, entity_key: str) -> Record:
    return Record(
        record_id=record_id,
        site_id=site_id,
        task_id=f"t-{record_id}",
        schema_id=schema_id,
        schema_version="1.0",
        entity_key=entity_key,
        content_hash=hashlib.sha256(record_id.encode()).hexdigest(),
        data={"id": record_id},
        extracted_at=NOW - timedelta(days=1),
    )


def _age_file(path: Path, dt: datetime) -> None:
    epoch = dt.timestamp()
    os.utime(path, (epoch, epoch))


def test_builtin_policy_bindings_and_global_limits() -> None:
    pol = StoragePolicy()
    assert pol.normal_artifact_ttl_days == 14
    assert pol.diagnostic_artifact_ttl_days == 60
    assert pol.artifact_max_bytes == 5 * 1024**3
    assert pol.succeeded_task_ttl_days == 30
    assert pol.event_ttl_days == 90

    daily = pol.resolve(schema_id="ranking.item")
    assert daily.name == "daily_lossless" and daily.hot_days == 90
    assert daily.lossless_cold and daily.daily_detail_cold and daily.monthly_summary

    for schema in ("ranking.intraday", "metric.tick"):
        hf = pol.resolve(schema_id=schema)
        assert hf.name == "high_freq_decay"
        assert hf.hot_days == 14 and hf.warm_days == 90
        assert hf.downsample_warm and hf.weekly_summary and hf.monthly_summary

    for schema in ("comment.item", "article.item"):
        ta = pol.resolve(schema_id=schema)
        assert ta.name == "text_archive" and ta.hot_days == 90
        assert ta.cold_mode == "monthly_zstd_archive" and ta.lossless_cold
        assert isinstance(ta.min_signal_filter, MinSignalFilterConfig)
        assert ta.min_signal_filter.enabled is False


def test_policy_overrides_by_site_and_schema() -> None:
    custom = RetentionPolicy(name="custom_short", hot_days=3, warm_days=30)
    pol = StoragePolicy(
        schema_overrides={"ranking.item": "high_freq_decay"},
        site_overrides={"special_site": custom},
    )
    assert pol.resolve(schema_id="ranking.item").name == "high_freq_decay"
    assert pol.resolve(site_id="special_site", schema_id="ranking.item").name == (
        "custom_short"
    )
    assert pol.resolve(schema_id="article.item").name == "text_archive"
    with pytest.raises(ValueError, match="Unknown retention policy"):
        StoragePolicy(schema_overrides={"x": "does_not_exist"}).resolve(schema_id="x")


def test_collect_storage_stats_layers_rows_and_distributions(tmp_path: Path) -> None:
    rs = RecordStore(tmp_path / "records.db")
    rs.save(_record("r1", "site_a", "ranking.item", "e1"))
    rs.save(_record("r2", "site_a", "ranking.item", "e2"))
    rs.save(_record("r3", "site_b", "comment.item", "c1"))
    rs.close()

    ts_store = TaskStore(tmp_path / "tasks.db")
    ts_store.enqueue(
        Task(
            task_id="t1", site_id="site_a", worker_type="watch", action="poll",
            idempotency_key="k1", next_run_at=NOW, created_at=NOW, updated_at=NOW,
        ),
        now=NOW,
    )
    ts_store.close()

    es = EventStore(tmp_path / "events.db")
    es.append(
        Event(
            event_id="ev1", event_type="custom", site_id="site_a",
            message="hello", created_at=NOW,
        )
    )
    es.close()

    # Extra db/ dir file, lake, media, and normal + diagnostic artifacts.
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "notes.bin").write_bytes(b"d" * 40)
    (tmp_path / "lake").mkdir()
    (tmp_path / "lake" / "part-0.parquet").write_bytes(b"p" * 50)
    (tmp_path / "media" / "site_a").mkdir(parents=True)
    (tmp_path / "media" / "site_a" / "v.mp4").write_bytes(b"m" * 60)

    store = ArtifactStore(tmp_path / "artifacts")
    store.save("art-n", "site_a", "t1", b"x" * 100, "image/png")
    diag = store.save("art-d", "site_b", "t2", b"y" * 200, "image/png")
    store.set_retention_class(diag, "diagnostic")

    before_files = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
    stats = collect_storage_stats(tmp_path)
    after_files = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}

    assert before_files == after_files, "collect_storage_stats must not create files"
    assert set(stats.layers) == {"db", "lake", "artifacts", "media"}

    db_layer = stats.layers["db"]
    assert db_layer.tables["records"] == 3
    assert db_layer.tables["entity_latest"] == 3
    assert db_layer.tables["tasks"] == 1
    assert db_layer.tables["events"] == 1
    assert db_layer.by_site == {"site_a": 2, "site_b": 1}
    assert db_layer.by_schema == {"ranking.item": 2, "comment.item": 1}
    assert db_layer.file_count >= 4  # 3 root .db files + db/notes.bin

    assert stats.layers["lake"].file_count == 1 and stats.layers["lake"].byte_size == 50
    assert stats.layers["media"].file_count == 1 and stats.layers["media"].byte_size == 60
    art_layer = stats.layers["artifacts"]
    assert art_layer.file_count == 2
    assert art_layer.by_site == {"site_a": 1, "site_b": 1}
    assert art_layer.by_retention == {"normal": 1, "diagnostic": 1}
    assert stats.total_files > 0 and stats.total_bytes > 0
    assert stats.to_dict()["total_files"] == stats.total_files


def _seed_tasks_for_gc(data_dir: Path) -> tuple[TaskStore, dict[str, str]]:
    store = TaskStore(data_dir / "tasks.db")
    ids = {
        "old_succ": "task-old-succ",
        "recent_succ": "task-recent-succ",
        "dead": "task-dead",
        "retry": "task-retry",
        "pending": "task-pending",
    }

    def enqueue(tid: str, status_hint_ts: datetime, key: str, max_attempts: int = 3) -> None:
        store.enqueue(
            Task(
                task_id=tid, site_id="s", worker_type="watch", action="poll",
                idempotency_key=key, max_attempts=max_attempts,
                next_run_at=status_hint_ts, created_at=status_hint_ts,
                updated_at=status_hint_ts,
            ),
            now=status_hint_ts,
        )

    t_old = NOW - timedelta(days=40)
    enqueue(ids["old_succ"], t_old, "k-old")
    store.claim_next("watch", "w", now=t_old)
    store.mark_succeeded(ids["old_succ"], "w", now=t_old + timedelta(days=1))

    enqueue(ids["recent_succ"], NOW - timedelta(days=5), "k-rec")
    store.claim_next("watch", "w", now=NOW - timedelta(days=5))
    store.mark_succeeded(ids["recent_succ"], "w", now=NOW - timedelta(days=5))

    t_dead = NOW - timedelta(days=40)
    enqueue(ids["dead"], t_dead, "k-dead", max_attempts=1)
    store.claim_next("watch", "w", now=t_dead)
    store.mark_failed(ids["dead"], "w", "fatal", retryable=False, now=t_dead)

    t_retry = NOW - timedelta(days=40)
    enqueue(ids["retry"], t_retry, "k-retry", max_attempts=5)
    store.claim_next("watch", "w", now=t_retry)
    store.mark_failed(ids["retry"], "w", "flaky", retryable=True, now=t_retry)

    t_pend = NOW - timedelta(days=40)
    enqueue(ids["pending"], t_pend, "k-pend")
    return store, ids


def test_gc_tiered_ttl_quota_dry_run_and_failed_task_preservation(
    tmp_path: Path,
) -> None:
    store, ids = _seed_tasks_for_gc(tmp_path)
    es = EventStore(tmp_path / "events.db")
    for eid, age_days in (("ev-old", 100), ("ev-new", 5)):
        es.append(
            Event(
                event_id=eid, event_type="custom", site_id="s", message=eid,
                created_at=NOW - timedelta(days=age_days),
            )
        )

    ast = ArtifactStore(tmp_path / "artifacts")
    # 20-day normal (delete), 10-day normal (keep), 35-day diagnostic (keep),
    # 65-day diagnostic (delete).
    p_n_old = tmp_path / "artifacts" / ast.save(
        "n-old", "s", "t1", b"n-old", "image/png",
        fetched_at=NOW - timedelta(days=20),
    ).storage_uri
    p_n_keep = tmp_path / "artifacts" / ast.save(
        "n-keep", "s", "t1", b"n-keep", "image/png",
        fetched_at=NOW - timedelta(days=10),
    ).storage_uri
    p_d_keep = tmp_path / "artifacts" / ast.save(
        "d-keep", "s", "t1", b"d-keep", "image/png",
        fetched_at=NOW - timedelta(days=35),
    ).storage_uri
    p_d_old = tmp_path / "artifacts" / ast.save(
        "d-old", "s", "t1", b"d-old-payload", "image/png",
        fetched_at=NOW - timedelta(days=65),
    ).storage_uri
    _age_file(p_n_old, NOW - timedelta(days=20))
    _age_file(p_n_keep, NOW - timedelta(days=10))
    _age_file(p_d_keep, NOW - timedelta(days=35))
    _age_file(p_d_old, NOW - timedelta(days=65))
    ast.set_retention_class(p_d_keep, "diagnostic", now=NOW)
    ast.set_retention_class(p_d_old, "diagnostic", now=NOW)
    d_old_sidecar = ArtifactStore.meta_path_for(p_d_old)
    assert d_old_sidecar.is_file()

    # Set updated_at on rows directly to avoid clock microsecond drift; TaskStore
    # already stored explicit ISO strings above, so cutoffs compare cleanly.
    db_files_before = {
        name: (tmp_path / name).stat().st_size
        for name in ("tasks.db", "events.db")
    }

    # --- dry-run: zero side effects ---
    dry = run_storage_gc(tmp_path, StoragePolicy(), dry_run=True, now=NOW)
    assert dry.dry_run is True
    assert dry.files_deleted == 2 and dry.ttl_artifacts_deleted == 2
    assert dry.tasks_deleted == 1 and dry.events_deleted == 1
    assert dry.rows_deleted == 2
    assert p_n_old.exists() and p_d_old.exists() and d_old_sidecar.exists()
    assert store.count_all() == 5 and len(es.query(limit=100)) == 2
    assert store.count_by_status("dead_letter") == 1
    assert store.count_by_status("retry_wait") == 1
    assert store.count_by_status("pending") == 1
    for name, size in db_files_before.items():
        assert (tmp_path / name).stat().st_size == size

    # --- real run ---
    report = run_storage_gc(tmp_path, StoragePolicy(), dry_run=False, now=NOW)
    assert report.dry_run is False
    assert report.files_deleted == 2 and report.ttl_artifacts_deleted == 2
    assert not p_n_old.exists() and not p_d_old.exists()
    assert not d_old_sidecar.exists(), "sidecar must be removed with snapshot"
    assert p_n_keep.exists() and p_d_keep.exists()

    assert report.tasks_deleted == 1 and report.events_deleted == 1
    assert report.rows_deleted == 2
    assert store.get_task(ids["old_succ"]) is None
    assert store.get_task(ids["recent_succ"]) is not None
    assert store.get_task(ids["dead"]) is not None  # failed task kept
    assert store.get_task(ids["retry"]) is not None  # retry_wait task kept
    assert store.get_task(ids["pending"]) is not None  # active task kept
    assert [e.event_id for e in es.query(limit=100)] == ["ev-new"]
    assert len(report.vacuumed_dbs) == 2
    assert report.vacuum_errors == []
    assert report.db_bytes_reclaimed >= 0 and report.bytes_freed > 0
    assert report.to_dict()["rows_deleted"] == 2

    store.close()
    es.close()


def test_gc_quota_hard_cap_evicts_normal_oldest_first_and_spares_diagnostic(
    tmp_path: Path,
) -> None:
    ast = ArtifactStore(tmp_path / "artifacts")
    paths: dict[str, Path] = {}
    specs = [
        ("old_n1", 1000, 3, False),
        ("old_n2", 1000, 2, False),
        ("new_n3", 1000, 1, False),
        ("diag", 2000, 4, True),
    ]
    for art_id, size, age_days, is_diag in specs:
        art = ast.save(art_id, "s", "t", b"z" * size, "image/png", fetched_at=NOW)
        p = tmp_path / "artifacts" / art.storage_uri
        _age_file(p, NOW - timedelta(days=age_days))
        if is_diag:
            ast.set_retention_class(p, "diagnostic")
        paths[art_id] = p

    # Total = 5000 B; max = 3500 B -> evict old_n1 (4000 left) then old_n2 (3000 <= 3500).
    pol = StoragePolicy(artifact_max_bytes=3500)
    report = run_storage_gc(tmp_path, pol, now=NOW)
    assert report.ttl_artifacts_deleted == 0
    assert report.quota_artifacts_evicted == 2
    assert report.quota_bytes_evicted == 2000
    assert not paths["old_n1"].exists()
    assert not paths["old_n2"].exists()
    assert paths["new_n3"].exists()
    assert paths["diag"].exists(), "diagnostic snapshots are spared from quota eviction"

    # If quota is below total diagnostic size alone, diagnostic is still never evicted.
    report2 = run_storage_gc(
        tmp_path, StoragePolicy(artifact_max_bytes=500), now=NOW
    )
    assert report2.quota_artifacts_evicted == 1
    assert not paths["new_n3"].exists()
    assert paths["diag"].exists()


def test_gc_supports_db_subfolder_location(tmp_path: Path) -> None:
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    store = TaskStore(db_dir / "tasks.db")
    t_old = NOW - timedelta(days=40)
    store.enqueue(
        Task(
            task_id="t1", site_id="s", worker_type="watch", action="poll",
            idempotency_key="k1", next_run_at=t_old, created_at=t_old, updated_at=t_old,
        ),
        now=t_old,
    )
    store.claim_next("watch", "w", now=t_old)
    store.mark_succeeded("t1", "w", now=t_old)
    store.close()

    dry = run_storage_gc(tmp_path, StoragePolicy(), dry_run=True, now=NOW)
    assert dry.tasks_deleted == 1
    report = run_storage_gc(tmp_path, StoragePolicy(), now=NOW)
    assert report.tasks_deleted == 1

    conn = sqlite3.connect(str(db_dir / "tasks.db"))
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    conn.close()


def test_gc_cleans_stale_orphan_parts_and_keeps_active_parts(tmp_path: Path) -> None:
    parts = tmp_path / "artifacts" / ".parts"
    parts.mkdir(parents=True)
    stale = parts / "stale-task.part"
    stale.write_bytes(b"x" * 1234)
    _age_file(stale, NOW - timedelta(hours=48))
    active = parts / "active-task.part"
    active.write_bytes(b"y" * 50)
    _age_file(active, NOW - timedelta(minutes=5))

    pol = StoragePolicy(orphan_part_ttl_hours=24, artifact_max_bytes=10)

    dry = run_storage_gc(tmp_path, pol, dry_run=True, now=NOW)
    assert dry.orphan_parts_deleted == 1
    assert dry.orphan_part_bytes_freed == 1234
    assert dry.files_deleted == 1 and dry.artifacts_bytes_freed == 1234
    assert stale.exists() and active.exists()

    report = run_storage_gc(tmp_path, pol, now=NOW)
    assert report.orphan_parts_deleted == 1
    assert report.orphan_part_bytes_freed == 1234
    assert report.quota_artifacts_evicted == 0  # active .part is not quota-evicted
    assert report.to_dict()["orphan_parts_deleted"] == 1
    assert not stale.exists()
    assert active.exists()
