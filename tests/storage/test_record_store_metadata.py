"""RecordStore pool/archetype stamping and idempotent legacy migration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from yggdrasil.contracts.record import Record
from yggdrasil.storage.record_store import RecordStore

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _record(
    record_id: str,
    *,
    site_id: str = "demo",
    schema_id: str = "ranking.item",
    entity_key: str = "k1",
    pool: str | None = None,
    archetype: str | None = None,
) -> Record:
    data = {"title": record_id}
    return Record(
        record_id=record_id,
        site_id=site_id,
        task_id="t1",
        schema_id=schema_id,
        schema_version="1.0",
        entity_key=entity_key,
        content_hash=hashlib.sha256(record_id.encode()).hexdigest(),
        data=data,
        extracted_at=T0,
        pool=pool,
        archetype=archetype,
    )


def _create_legacy_db(path: Path) -> None:
    """Create a pre-Slice-12A records.db without pool/archetype columns."""
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE records (
            record_id      TEXT PRIMARY KEY,
            site_id        TEXT NOT NULL,
            task_id        TEXT NOT NULL,
            artifact_id    TEXT,
            schema_id      TEXT NOT NULL,
            schema_version TEXT NOT NULL,
            entity_key     TEXT NOT NULL,
            content_hash   TEXT NOT NULL,
            data           TEXT NOT NULL,
            extracted_at   TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE entity_latest (
            site_id      TEXT NOT NULL,
            schema_id    TEXT NOT NULL,
            entity_key   TEXT NOT NULL,
            record_id    TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            extracted_at TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (site_id, schema_id, entity_key)
        );
        """
    )
    rows = [
        ("r1", "bangumi_rank", "ranking.item", "bgm:1"),
        ("r2", "learning_scientists", "article.item", "ls:1"),
        ("r3", "target_static_html", "docs.page", "page:1"),
        ("r4", "demo", "custom.schema", "c:1"),
    ]
    for rid, site_id, schema_id, entity_key in rows:
        data = {"title": rid, "n": 42}
        conn.execute(
            "INSERT INTO records (record_id, site_id, task_id, artifact_id, "
            "schema_id, schema_version, entity_key, content_hash, data, extracted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rid,
                site_id,
                "t1",
                None,
                schema_id,
                "1.0",
                entity_key,
                hashlib.sha256(rid.encode()).hexdigest(),
                json.dumps(data, ensure_ascii=False),
                T0.isoformat(),
            ),
        )
    conn.commit()
    conn.close()


def test_save_stamps_pool_and_archetype_from_defaults_and_overrides(tmp_path: Path) -> None:
    store = RecordStore(tmp_path / "records.db")
    try:
        store.save(_record("r1", schema_id="ranking.item"))
        rec = store.latest("demo", "k1")
        assert rec is not None
        assert rec.pool == "daily_ranks"
        assert rec.archetype == "snapshot"

        store.save(
            _record("r2", schema_id="article.item", entity_key="k2"),
            pool="corpus",
            archetype="document",
        )
        doc = store.latest("demo", "k2")
        assert doc is not None and doc.pool == "corpus" and doc.archetype == "document"

        store.save(
            _record(
                "r3",
                schema_id="custom.schema",
                entity_key="k3",
                pool="custom_pool",
                archetype="event",
            )
        )
        custom = store.latest("demo", "k3")
        assert custom is not None
        assert custom.pool == "custom_pool" and custom.archetype == "event"
    finally:
        store.close()


def test_legacy_db_migration_backfills_and_preserves_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "records.db"
    _create_legacy_db(db_path)

    store = RecordStore(db_path)
    try:
        cols = {
            str(row[1])
            for row in store._conn.execute("PRAGMA table_info(records);").fetchall()
        }
        assert {"pool", "archetype"} <= cols
        indexes = {
            str(row[0])
            for row in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            ).fetchall()
        }
        assert "idx_records_site_pool_archetype" in indexes
        assert "idx_records_pool_archetype" in indexes

        by_id = {
            row["record_id"]: row
            for row in store._conn.execute("SELECT * FROM records;").fetchall()
        }
        assert set(by_id) == {"r1", "r2", "r3", "r4"}
        assert json.loads(by_id["r1"]["data"]) == {"title": "r1", "n": 42}
        assert (by_id["r1"]["pool"], by_id["r1"]["archetype"]) == (
            "daily_ranks",
            "snapshot",
        )
        assert (by_id["r2"]["pool"], by_id["r2"]["archetype"]) == (
            "corpus",
            "document",
        )
        assert (by_id["r3"]["pool"], by_id["r3"]["archetype"]) == (
            "test_targets",
            "snapshot",
        )
        assert (by_id["r4"]["pool"], by_id["r4"]["archetype"]) == (
            "default",
            "snapshot",
        )
        # entity_latest was backfilled from legacy rows too.
        assert len(store.list_entity_latest(limit=10)) == 4
    finally:
        store.close()

    # Re-open is idempotent: explicit values are not overwritten and rows intact.
    store2 = RecordStore(db_path)
    try:
        store2.save(
            _record(
                "r1",
                site_id="bangumi_rank",
                schema_id="ranking.item",
                entity_key="bgm:1",
                pool="manual_pool",
                archetype="event",
            )
        )
    finally:
        store2.close()

    store3 = RecordStore(db_path)
    try:
        rows = {
            row["record_id"]: row
            for row in store3._conn.execute("SELECT * FROM records;").fetchall()
        }
        assert set(rows) == {"r1", "r2", "r3", "r4"}
        assert rows["r1"]["pool"] == "manual_pool"
        assert rows["r1"]["archetype"] == "event"
        assert rows["r2"]["pool"] == "corpus"
        assert len(rows) == 4
    finally:
        store3.close()
