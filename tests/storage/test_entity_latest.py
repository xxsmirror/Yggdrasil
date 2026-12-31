"""entity_latest permanent anchor tests: sync, legacy backfill, and Watch diff."""

from __future__ import annotations

import gc
import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

T0 = datetime(2026, 1, 1, tzinfo=UTC)

CONNECTOR = '''"""Connector emitting one ranking record controlled by task params."""

from __future__ import annotations

import hashlib
import json

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record


def run(task, ctx):
    data = {"entity": task.params["entity"], "v": task.params["ver"]}
    digest = hashlib.sha256(
        json.dumps(data, sort_keys=True).encode("utf-8")
    ).hexdigest()
    rec = Record(
        record_id=f"{task.task_id}-rec",
        site_id=task.site_id,
        task_id=task.task_id,
        schema_id="ranking.item",
        schema_version="1.0",
        entity_key=task.params["entity"],
        content_hash=digest,
        data=data,
        extracted_at=task.created_at,
    )
    return PluginResult(records=[rec])
'''


def _rec(
    record_id: str,
    entity_key: str,
    value: int,
    *,
    schema_id: str = "ranking.item",
    extracted_at: datetime = T0,
) -> Record:
    data = {"entity": entity_key, "v": value}
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return Record(
        record_id=record_id,
        site_id="demo",
        task_id=f"task-{record_id}",
        schema_id=schema_id,
        schema_version="1.0",
        entity_key=entity_key,
        content_hash=digest,
        data=data,
        extracted_at=extracted_at,
    )


def test_entity_latest_syncs_on_save_and_updates(tmp_path: Path) -> None:
    rs = RecordStore(tmp_path / "records.db")
    try:
        r1 = _rec("r1", "e1", 1, extracted_at=T0)
        rs.save(r1)
        anchor = rs.get_entity_latest("demo", "ranking.item", "e1")
        assert anchor is not None
        assert anchor.record_id == "r1" and anchor.content_hash == r1.content_hash
        assert anchor.extracted_at == T0

        r2 = _rec("r2", "e1", 2, extracted_at=T0 + timedelta(hours=2))
        rs.save(r2)
        updated = rs.get_entity_latest("demo", "ranking.item", "e1")
        assert updated is not None
        assert updated.record_id == "r2" and updated.content_hash == r2.content_hash

        # Different schema_id shares entity_key without colliding on PK.
        other_schema = _rec("r3", "e1", 9, schema_id="metric.tick", extracted_at=T0)
        rs.save(other_schema)
        assert len(rs.list_entity_latest(site_id="demo")) == 2
        assert rs.latest_anchor("demo", "missing") is None
        assert rs.list_entity_latest(schema_id="ranking.item")[0].record_id == "r2"
    finally:
        rs.close()


def _build_legacy_db(db_path: Path) -> None:
    """Create an old-format records.db containing only the records table."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE records (
            record_id TEXT PRIMARY KEY, site_id TEXT NOT NULL, task_id TEXT NOT NULL,
            artifact_id TEXT, schema_id TEXT NOT NULL, schema_version TEXT NOT NULL,
            entity_key TEXT NOT NULL, content_hash TEXT NOT NULL, data TEXT NOT NULL,
            extracted_at TEXT NOT NULL
        )
        """
    )
    recs = [
        _rec("old-1", "e1", 1, extracted_at=T0),
        _rec("new-1", "e1", 2, extracted_at=T0 + timedelta(days=1)),
        _rec("only-2", "e2", 7, extracted_at=T0),
    ]
    for r in recs:
        conn.execute(
            "INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                r.record_id, r.site_id, r.task_id, None, r.schema_id,
                r.schema_version, r.entity_key, r.content_hash,
                json.dumps(r.data), r.extracted_at.isoformat(),
            ),
        )
    conn.commit()
    conn.close()


def test_entity_latest_backfills_legacy_db_once(tmp_path: Path) -> None:
    db_path = tmp_path / "records.db"
    _build_legacy_db(db_path)

    rs = RecordStore(db_path)
    try:
        anchors = rs.list_entity_latest(site_id="demo", limit=10)
        assert len(anchors) == 2
        by_entity = {a.entity_key: a for a in anchors}
        assert by_entity["e1"].record_id == "new-1"
        assert by_entity["e2"].record_id == "only-2"
    finally:
        rs.close()

    # A later write updates anchor; reopening must NOT overwrite it from backfill.
    rs2 = RecordStore(db_path)
    rs2.save(_rec("newest-1", "e1", 99, extracted_at=T0 + timedelta(days=2)))
    rs2.close()

    rs3 = RecordStore(db_path)
    try:
        anchor = rs3.get_entity_latest("demo", "ranking.item", "e1")
        assert anchor is not None and anchor.record_id == "newest-1"
        assert len(rs3.list_entity_latest(site_id="demo")) == 2
    finally:
        rs3.close()


def test_entity_latest_does_not_regress_on_out_of_order_extracted_at(
    tmp_path: Path,
) -> None:
    rs = RecordStore(tmp_path / "records.db")
    try:
        rs.save(_rec("newer", "e1", 2, extracted_at=T0 + timedelta(hours=5)))
        rs.save(_rec("older", "e1", 1, extracted_at=T0 + timedelta(hours=1)))
        anchor = rs.get_entity_latest("demo", "ranking.item", "e1")
        assert anchor is not None
        assert anchor.record_id == "newer"
        assert anchor.extracted_at == T0 + timedelta(hours=5)
        # The older record row is still persisted; only the anchor stays monotonic.
        assert len(rs.list_by_site("demo")) == 2

        # Equal extracted_at is allowed to update (deterministic last-write-wins).
        rs.save(_rec("same-ts", "e1", 3, extracted_at=T0 + timedelta(hours=5)))
        updated = rs.get_entity_latest("demo", "ranking.item", "e1")
        assert updated is not None and updated.record_id == "same-ts"
    finally:
        rs.close()


def test_metadata_migration_rolls_back_atomically_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yggdrasil.storage.record_store as record_store_mod

    db_path = tmp_path / "records.db"
    _build_legacy_db(db_path)

    def _boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("simulated crash during backfill")

    monkeypatch.setattr(record_store_mod, "resolve_pool", _boom)
    with pytest.raises(RuntimeError, match="simulated crash during backfill"):
        RecordStore(db_path)
    gc.collect()

    conn = sqlite3.connect(str(db_path))
    try:
        columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(records);").fetchall()
        }
        assert "pool" not in columns
        assert "archetype" not in columns
        assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 3
    finally:
        conn.close()

    monkeypatch.undo()
    rs = RecordStore(db_path)
    try:
        anchor = rs.get_entity_latest("demo", "ranking.item", "e1")
        assert anchor is not None and anchor.record_id == "new-1"
    finally:
        rs.close()


def test_watch_diff_survives_records_archival_without_false_new(tmp_path: Path) -> None:
    site_dir = tmp_path / "sites" / "anchor_demo"
    site_dir.mkdir(parents=True)
    (site_dir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "site_id": "anchor_demo",
                "name": "Anchor Demo",
                "version": "1.0",
                "mode": "full",
                "fetch_details": True,
                "workers": ["watch"],
                "capabilities": [],
                "rate_limit": {"requests_per_minute": 6000, "max_concurrency": 1},
                "export": {
                    "entry_worker": "watch",
                    "entry_action": "poll",
                    "default_sink": "json",
                    "extra_assets": [],
                },
            }
        ),
        encoding="utf-8",
    )
    (site_dir / "connector.py").write_text(CONNECTOR, encoding="utf-8")

    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=tmp_path / "sites",
    )

    def run_round(idx: int, ver: int) -> None:
        ts = T0 + timedelta(hours=idx)
        task = Task(
            task_id=f"t{idx}",
            site_id="anchor_demo",
            worker_type="watch",
            action="poll",
            params={"entity": "item-1", "ver": ver},
            idempotency_key=f"poll-{idx}",
            next_run_at=ts,
            created_at=ts,
            updated_at=ts,
        )
        task_store.enqueue(task, now=ts)
        worker.run_once(now=ts)

    try:
        # Round 1: first sight -> 1 diff, 1 row in records.
        run_round(1, 1)
        assert record_store.list_by_site("anchor_demo") != []
        diffs1 = event_store.query(event_type="diff_detected")
        assert len(diffs1) == 1 and diffs1[0].metadata["first_seen"] is True

        # Simulate hot-layer GC archiving / pruning historical records rows.
        raw_conn = sqlite3.connect(str(tmp_path / "records.db"))
        raw_conn.execute("DELETE FROM records")
        raw_conn.commit()
        raw_conn.close()
        assert record_store.list_by_site("anchor_demo") == []
        # Anchor must still remember the entity's content_hash.
        assert record_store.latest_anchor("anchor_demo", "item-1") is not None

        # Round 2: identical content -> MUST NOT be misreported as first-seen.
        run_round(2, 1)
        assert record_store.list_by_site("anchor_demo") == []
        assert len(event_store.query(event_type="diff_detected")) == 1

        # Round 3: real content change -> diff with first_seen=False + graph task.
        run_round(3, 2)
        diffs3 = event_store.query(event_type="diff_detected")
        assert len(diffs3) == 2 and diffs3[-1].metadata["first_seen"] is False
        assert len(record_store.list_by_site("anchor_demo")) == 1
        graph_tasks = task_store.list_tasks(worker_type="graph")
        assert len(graph_tasks) == 1
    finally:
        task_store.close()
        record_store.close()
        event_store.close()
