"""Offline tests for two-phase atomic cold-layer Parquet archiving."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.archiver import run_storage_archive
from yggdrasil.storage.manifest import (
    advance_watermark,
    load_manifest,
    manifest_path,
    save_manifest,
)
from yggdrasil.storage.policy import StoragePolicy
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore
from yggdrasil.runtime.workers.watch.watch import WatchWorker

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rec(
    rid: str,
    *,
    schema_id: str = "ranking.item",
    site_id: str = "douban",
    entity_key: str = "e1",
    extracted_at: datetime,
    data: dict,
) -> Record:
    return Record(
        record_id=rid,
        site_id=site_id,
        task_id=f"task-{rid}",
        schema_id=schema_id,
        schema_version="1.0",
        entity_key=entity_key,
        content_hash=_sha(f"content-{rid}"),
        data=data,
        extracted_at=extracted_at,
    )


def _read_all_detail_rows(data_dir: Path, schema_id: str) -> list[dict]:
    manifest = load_manifest(data_dir)
    batches = manifest["watermarks"][schema_id]["batches"]
    rows: list[dict] = []
    for b in batches:
        rows.extend(pq.read_table(str(data_dir / b["path"])).to_pylist())
    return rows


def test_archive_end_to_end_typed_sorted_entities_and_watch_diff(tmp_path: Path) -> None:
    cutoff = NOW - timedelta(days=90)  # 2026-09-28T12:00:00+00:00
    store = RecordStore(tmp_path / "records.db")
    d1 = datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    d2 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    d3 = datetime(2026, 7, 10, 8, 0, tzinfo=UTC)
    r1 = _rec(
        "r1", entity_key="book_1", extracted_at=d1,
        data={
            "board": "book", "rank": 10, "title": "Old Title", "url": "https://ex/1",
            "metric_name": "rating", "metric_value": 8.5, "summary": "old sum",
            "tags": ["a", "b"], "author": "AuthorX", "votes": 100,
        },
    )
    # r2 has None metric_value and None url -> entity card falls back for url.
    r2 = _rec(
        "r2", entity_key="book_1", extracted_at=d2,
        data={
            "board": "book", "rank": 5, "title": "New Title", "url": None,
            "metric_name": "rating", "metric_value": None, "summary": "new sum",
            "tags": ["a"], "author": "AuthorY",
        },
    )
    r3 = _rec(
        "r3", entity_key="movie_1", extracted_at=d3,
        data={"board": "movie", "rank": 1, "title": "M1", "metric_value": 9.1, "tags": []},
    )
    r4_recent = _rec(
        "r4_recent", entity_key="book_3", extracted_at=datetime(2026, 12, 1, tzinfo=UTC),
        data={"board": "book", "rank": 2, "title": "Recent"},
    )
    r5_boundary = _rec(
        "r5_boundary", entity_key="book_4", extracted_at=cutoff,
        data={"board": "book", "rank": 3, "title": "Exact cutoff"},
    )
    for rec in (r1, r2, r3, r4_recent, r5_boundary):
        store.save(rec)
    store.close()

    report = run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    assert report.dry_run is False
    assert report.rows_archived == 3
    assert report.hot_rows_deleted == 3
    assert report.batches_written == 3  # May, June, July partitions
    assert report.manifest_updated is True

    # Manifest + sha256 + watermark.
    raw_manifest = json.loads(manifest_path(tmp_path).read_text(encoding="utf-8"))
    assert raw_manifest["format_version"] == 1
    wm_entry = raw_manifest["watermarks"]["ranking.item"]
    assert wm_entry["archived_before_utc"] == cutoff.isoformat()
    assert sum(b["rows"] for b in wm_entry["batches"]) == 3
    for b in wm_entry["batches"]:
        p = tmp_path / b["path"]
        assert p.is_file() and ".tmp" not in p.name
        assert b["path"].startswith("lake/records/schema_id=ranking.item/year=")
        assert b["sha256"] == _file_sha(p)
        assert b["tier"] == "cold" and b["granularity"] == "detail"
        # Zstd compression on every column chunk.
        meta = pq.ParquetFile(str(p)).metadata
        for col in range(meta.num_columns):
            assert meta.row_group(0).column(col).compression == "ZSTD"

    # Strong types & promoted columns.
    all_rows = _read_all_detail_rows(tmp_path, "ranking.item")
    assert {r["record_id"] for r in all_rows} == {"r1", "r2", "r3"}
    one_table = pq.read_table(str(tmp_path / wm_entry["batches"][0]["path"]))
    schema = one_table.schema
    assert schema.field("rank").type == pa.int64()
    assert schema.field("metric_value").type == pa.float64()
    assert schema.field("board").type == pa.string()
    assert schema.field("tags").type == pa.list_(pa.string())
    assert schema.field("extracted_at").type == pa.timestamp("us", tz="UTC")
    assert schema.field("extra_json").type == pa.string()
    assert "data_json" not in schema.names

    r1_out = next(r for r in all_rows if r["record_id"] == "r1")
    assert json.loads(r1_out["extra_json"]) == {"author": "AuthorX", "votes": 100}
    assert r1_out["tags"] == ["a", "b"]

    # Sorting check: within every partition file, (site_id, board, entity_key, extracted_at) sorted.
    for b in wm_entry["batches"]:
        t = pq.read_table(str(tmp_path / b["path"]), columns=["site_id", "board", "entity_key", "extracted_at"])
        keys = [
            (r["site_id"], r["board"] or "", r["entity_key"], r["extracted_at"])
            for r in t.to_pylist()
        ]
        assert keys == sorted(keys)

    # Entity cards deduplicated + first/last seen + latest static fields + url fallback.
    ent_path = tmp_path / "lake/entities/schema_id=ranking.item/site_id=douban/entities.parquet"
    assert ent_path.is_file()
    ent_rows = {r["entity_key"]: r for r in pq.read_table(str(ent_path)).to_pylist()}
    assert set(ent_rows) == {"book_1", "movie_1"}
    card = ent_rows["book_1"]
    assert card["first_seen_at"].replace(tzinfo=UTC) == d1
    assert card["last_seen_at"].replace(tzinfo=UTC) == d2
    assert card["title"] == "New Title"
    assert card["summary"] == "new sum"
    assert card["tags"] == ["a"]
    assert card["url"] == "https://ex/1"  # fallback from older record where latest is None

    # SQLite hot rows pruned by exact record_id; boundary & recent kept; entity_latest intact.
    conn_check = RecordStore(tmp_path / "records.db")
    try:
        left_ids = {
            r["record_id"]
            for r in conn_check._conn.execute("SELECT record_id FROM records").fetchall()
        }
        assert left_ids == {"r4_recent", "r5_boundary"}
        anchors = conn_check.list_entity_latest(limit=100)
        assert {a.entity_key for a in anchors} == {"book_1", "movie_1", "book_3", "book_4"}
        assert conn_check.latest_anchor("douban", "book_1", "ranking.item").content_hash == _sha("content-r2")

        # Watch diff after archive: unchanged content -> zero false first_seen;
        # changed content -> diff with first_seen=False + derived graph task.
        task_store = TaskStore(tmp_path / "tasks.db")
        event_store = EventStore(tmp_path / "events.db")
        art_store = ArtifactStore(tmp_path / "artifacts")
        try:
            worker = WatchWorker(
                task_store=task_store,
                artifact_store=art_store,
                record_store=conn_check,
                event_store=event_store,
                sites_dir=tmp_path / "sites",
            )
            parent_task = Task(
                task_id="watch-task-1", site_id="douban", worker_type="watch",
                action="poll", idempotency_key="watch-k", priority=10,
                next_run_at=NOW, created_at=NOW, updated_at=NOW,
            )
            same_as_r2 = r2.model_copy(update={"record_id": "r2_repeat", "extracted_at": NOW})
            worker._save_with_diff(same_as_r2, parent_task=parent_task, now=NOW)
            assert event_store.query(event_type="diff_detected") == []
            assert {r["record_id"] for r in conn_check._conn.execute("SELECT record_id FROM records").fetchall()} == {
                "r4_recent", "r5_boundary"
            }

            changed = same_as_r2.model_copy(
                update={"record_id": "r2_changed", "content_hash": _sha("changed-content")}
            )
            worker._save_with_diff(changed, parent_task=parent_task, now=NOW)
            events = event_store.query(event_type="diff_detected")
            assert len(events) == 1 and events[0].metadata["first_seen"] is False
            graph_tasks = task_store.list_tasks(worker_type="graph")
            assert len(graph_tasks) == 1
        finally:
            task_store.close()
            event_store.close()
    finally:
        conn_check.close()


def test_archive_generic_schema_sorting_and_schema_filter(tmp_path: Path) -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    store = RecordStore(tmp_path / "records.db")
    for idx, key in enumerate(["k2", "k1"]):
        store.save(
            _rec(
                f"doc_{key}", schema_id="docs.article", entity_key=key,
                extracted_at=datetime(2026, 1, idx + 1, tzinfo=UTC),
                data={"title": key, "body": "正文", "n": idx},
            )
        )
    store.save(
        _rec(
            "comment_old", schema_id="comment.item", extracted_at=datetime(2026, 1, 1, tzinfo=UTC),
            data={"title": "c", "text": "评论"},
        )
    )
    store.close()

    report = run_storage_archive(
        tmp_path, StoragePolicy(), now=now, older_than_days=30, schema_id="docs.article"
    )
    assert report.rows_archived == 2 and report.hot_rows_deleted == 2
    manifest = load_manifest(tmp_path)
    assert "comment.item" not in manifest["watermarks"]
    assert load_manifest(tmp_path)["watermarks"]["docs.article"]["archived_before_utc"] == (
        now - timedelta(days=30)
    ).isoformat()

    b = manifest["watermarks"]["docs.article"]["batches"][0]
    tbl = pq.read_table(str(tmp_path / b["path"]))
    assert "data_json" in tbl.schema.names and "extra_json" not in tbl.schema.names
    rows = tbl.to_pylist()
    # k1 has later extracted_at (Jan 2) than k2 (Jan 1), yet entity_key sort puts k1 first.
    assert [r["entity_key"] for r in rows] == ["k1", "k2"]
    assert json.loads(rows[0]["data_json"]) == {"title": "k1", "body": "正文", "n": 1}


def test_archive_dry_run_zero_side_effects(tmp_path: Path) -> None:
    store = RecordStore(tmp_path / "records.db")
    store.save(
        _rec("old", extracted_at=datetime(2026, 1, 1, tzinfo=UTC), data={"board": "b", "rank": 1})
    )
    store.close()
    before = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes()
        for p in tmp_path.rglob("*") if p.is_file()
    }
    report = run_storage_archive(tmp_path, StoragePolicy(), dry_run=True, now=NOW)
    assert report.dry_run is True and report.rows_archived == 1 and report.hot_rows_deleted == 0
    assert report.detail_paths and report.batches_written == 1
    after = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes()
        for p in tmp_path.rglob("*") if p.is_file()
    }
    assert before == after


def test_archive_crash_on_parquet_write_failure_keeps_hot_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RecordStore(tmp_path / "records.db")
    store.save(_rec("r_old1", extracted_at=datetime(2026, 1, 1, tzinfo=UTC), data={"board": "b", "rank": 1}))
    store.close()
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    manifest_before = manifest_path(tmp_path).read_bytes()

    store = RecordStore(tmp_path / "records.db")
    store.save(_rec("r_old2", extracted_at=datetime(2026, 2, 1, tzinfo=UTC), data={"board": "b", "rank": 2}))
    store.close()

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated parquet write crash")

    monkeypatch.setattr(pq, "write_table", boom)
    with pytest.raises(RuntimeError, match="simulated parquet write crash"):
        run_storage_archive(tmp_path, StoragePolicy(), now=NOW)

    assert manifest_path(tmp_path).read_bytes() == manifest_before
    check = RecordStore(tmp_path / "records.db")
    try:
        left = sorted(r["record_id"] for r in check._conn.execute("SELECT record_id FROM records").fetchall())
        assert left == ["r_old2"]  # zero rows deleted (r_old1 was already archived before crash)
        assert check.latest_anchor("douban", "e1", "ranking.item") is not None
    finally:
        check.close()
    assert not list(tmp_path.rglob("*.tmp"))


def test_archive_rejects_unsafe_schema_id_path_traversal(tmp_path: Path) -> None:
    store = RecordStore(tmp_path / "records.db")
    store.save(
        _rec(
            "r1",
            extracted_at=datetime(2026, 1, 1, tzinfo=UTC),
            data={"board": "b", "rank": 1},
        )
    )
    store.close()

    for bad in ("../evil", "a/b", "a\\b", "", "..", "ranking.item/../evil"):
        with pytest.raises(ValueError, match="Unsafe schema_id"):
            run_storage_archive(tmp_path, StoragePolicy(), now=NOW, schema_id=bad)
    assert not (tmp_path / "evil").exists()
    assert not (tmp_path / "lake").exists()


def test_archive_stage3_failure_rerun_recovers_without_duplicate_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yggdrasil.storage.archiver as archiver_mod

    store = RecordStore(tmp_path / "records.db")
    store.save(
        _rec(
            "r1",
            extracted_at=datetime(2026, 1, 1, tzinfo=UTC),
            data={"board": "b", "rank": 1},
        )
    )
    store.save(
        _rec(
            "r2",
            extracted_at=datetime(2026, 3, 1, tzinfo=UTC),
            data={"board": "b", "rank": 2},
        )
    )
    store.close()

    original_delete = archiver_mod._delete_hot_record_ids
    calls = {"n": 0}

    def _failing_delete(db_path, record_ids):
        calls["n"] += 1
        raise RuntimeError("simulated Stage 3 delete failure")

    monkeypatch.setattr(archiver_mod, "_delete_hot_record_ids", _failing_delete)
    with pytest.raises(RuntimeError, match="simulated Stage 3 delete failure"):
        run_storage_archive(tmp_path, StoragePolicy(), now=NOW)

    manifest_after_fail = load_manifest(tmp_path)
    assert sum(
        b["rows"] for b in manifest_after_fail["watermarks"]["ranking.item"]["batches"]
    ) == 2
    pending = tmp_path / "lake" / "archive-pending.json"
    assert pending.is_file()

    # Hot rows still exist (manifest committed, Stage 3 failed) — add one more old row.
    store = RecordStore(tmp_path / "records.db")
    assert len(store.list_by_site("douban")) == 2
    store.save(
        _rec(
            "r3",
            extracted_at=datetime(2026, 2, 1, tzinfo=UTC),
            data={"board": "b", "rank": 3},
        )
    )
    store.close()

    monkeypatch.setattr(archiver_mod, "_delete_hot_record_ids", original_delete)
    report = run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    assert report.rows_archived == 1
    assert report.hot_rows_deleted == 3  # 2 recovered + 1 newly archived
    assert not pending.exists()

    store = RecordStore(tmp_path / "records.db")
    try:
        assert store.list_by_site("douban") == []
    finally:
        store.close()

    rows = _read_all_detail_rows(tmp_path, "ranking.item")
    record_ids = sorted(r["record_id"] for r in rows)
    assert record_ids == ["r1", "r2", "r3"]


def test_archive_streams_in_batches_preserving_all_rows(tmp_path: Path) -> None:
    store = RecordStore(tmp_path / "records.db")
    for idx in range(5):
        store.save(
            _rec(
                f"b{idx}",
                entity_key=f"e{idx % 2}",
                extracted_at=datetime(2026, 1, idx + 1, tzinfo=UTC),
                data={"board": "b", "rank": idx + 1, "metric_value": float(idx + 1)},
            )
        )
    store.close()

    report = run_storage_archive(tmp_path, StoragePolicy(), now=NOW, batch_size=2)
    assert report.rows_archived == 5
    assert report.hot_rows_deleted == 5
    manifest = load_manifest(tmp_path)
    batches = manifest["watermarks"]["ranking.item"]["batches"]
    assert len(batches) == 3  # chunks of 2, 2, 1 rows
    assert len({b["path"] for b in batches}) == 3
    assert sum(b["rows"] for b in batches) == 5
    rows = _read_all_detail_rows(tmp_path, "ranking.item")
    assert sorted(r["record_id"] for r in rows) == [f"b{i}" for i in range(5)]


def test_archive_crash_on_manifest_atomic_replace_keeps_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RecordStore(tmp_path / "records.db")
    store.save(_rec("r1", extracted_at=datetime(2026, 1, 1, tzinfo=UTC), data={"board": "b", "rank": 1}))
    store.close()
    run_storage_archive(tmp_path, StoragePolicy(), now=NOW)
    manifest_before = manifest_path(tmp_path).read_bytes()

    store = RecordStore(tmp_path / "records.db")
    store.save(_rec("r2", extracted_at=datetime(2026, 3, 1, tzinfo=UTC), data={"board": "b", "rank": 2}))
    store.close()
    before_anchor = RecordStore(tmp_path / "records.db")
    anchor_before = before_anchor.latest_anchor("douban", "e1", "ranking.item")
    before_anchor.close()

    real_replace = os.replace

    def flaky_replace(src: object, dst: object) -> None:
        if str(dst).endswith("manifest.json"):
            raise OSError("simulated disk failure on manifest replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    with pytest.raises(OSError, match="manifest replace"):
        run_storage_archive(tmp_path, StoragePolicy(), now=NOW)

    assert manifest_path(tmp_path).read_bytes() == manifest_before
    assert not manifest_path(tmp_path).with_name("manifest.json.tmp").exists()
    check = RecordStore(tmp_path / "records.db")
    try:
        left = sorted(r["record_id"] for r in check._conn.execute("SELECT record_id FROM records").fetchall())
        assert left == ["r2"]  # hot row never deleted when manifest commit fails
        assert check.latest_anchor("douban", "e1", "ranking.item") == anchor_before
    finally:
        check.close()


def test_manifest_atomic_helper_and_monotonic_watermark(tmp_path: Path) -> None:
    m = load_manifest(tmp_path)
    advance_watermark(m, "s", "2026-09-01T00:00:00+00:00")
    advance_watermark(m, "s", "2026-06-01T00:00:00+00:00")  # older -> ignored
    save_manifest(tmp_path, m, now_iso="2026-12-27T12:00:00+00:00")
    loaded = load_manifest(tmp_path)
    assert loaded["watermarks"]["s"]["archived_before_utc"] == "2026-09-01T00:00:00+00:00"


def test_lightweight_modules_never_import_pyarrow_or_archive_engines() -> None:
    # 1) AST check: zero top-level imports of pyarrow / archiver / rollup in guarded modules.
    guarded = [
        "src/yggdrasil/storage/__init__.py",
        "src/yggdrasil/storage/record_store.py",
        "src/yggdrasil/storage/artifact_store.py",
        "src/yggdrasil/runtime/workers/_dispatch.py",
    ]
    for rel in guarded:
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        top_nodes = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        mods: list[str] = []
        for n in top_nodes:
            if isinstance(n, ast.Import):
                mods.extend(a.name for a in n.names)
            elif n.module:
                mods.append(n.module)
        assert not any(
            m == "pyarrow" or m.startswith("pyarrow.")
            or "archiver" in m or "rollup" in m
            for m in mods
        ), f"top-level heavy/reverse import in {rel}: {mods}"

    # 2) Fresh interpreter import check: sys.modules never contains pyarrow/archiver/rollup.
    code = (
        "import sys; import yggdrasil.storage, yggdrasil.storage.record_store, "
        "yggdrasil.storage.artifact_store, yggdrasil.runtime.workers._dispatch; "
        "assert 'pyarrow' not in sys.modules; "
        "assert 'yggdrasil.storage.archiver' not in sys.modules; "
        "assert 'yggdrasil.storage.rollup' not in sys.modules; "
        "print('LIGHT_OK')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False
    )
    assert proc.returncode == 0 and "LIGHT_OK" in proc.stdout, proc.stderr


def test_missing_pyarrow_raises_friendly_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from yggdrasil.storage.rollup import run_storage_rollup

    monkeypatch.setitem(sys.modules, "pyarrow", None)
    for fn in (run_storage_archive, run_storage_rollup):
        with pytest.raises(RuntimeError) as exc_info:
            fn(tmp_path, StoragePolicy(), dry_run=True, now=NOW)
        msg = str(exc_info.value)
        assert 'python -m pip install -e ".[lake]"' in msg
