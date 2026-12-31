"""RecordStore & EventStore — SQLite WAL structured record library and
read-only event ledger.

* :class:`RecordStore` persists versioned :class:`~yggdrasil.contracts.record.Record`
  objects and lets callers fetch the latest record for a ``(site_id,
  entity_key)`` (used by future Watch diffing) or list records per site.
* :class:`EventStore` is an **append-only** audit ledger. It exposes only
  append + query helpers and contains no scheduling logic whatsoever.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from yggdrasil.contracts.archetype import (
    DEFAULT_ARCHETYPE,
    DEFAULT_POOL,
    resolve_archetype,
    resolve_pool,
)
from yggdrasil.contracts.event import Event
from yggdrasil.contracts.record import Record


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    return _utc(dt).isoformat()


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL;")
    cur.execute("PRAGMA busy_timeout=5000;")
    cur.execute("PRAGMA synchronous=NORMAL;")
    cur.execute("PRAGMA foreign_keys=ON;")
    cur.close()


@dataclass(frozen=True)
class EntityLatest:
    """Permanent lightweight anchor pointing at an entity's latest known state.

    Unlike ``records`` rows (which may be archived or pruned by lifecycle GC),
    anchor rows in ``entity_latest`` are tiny and persist, so Watch diffing can
    always recognize a previously seen ``content_hash`` as *not* first-seen.
    """

    site_id: str
    schema_id: str
    entity_key: str
    record_id: str
    content_hash: str
    extracted_at: datetime
    updated_at: datetime


class RecordStore:
    """SQLite WAL store for structured :class:`Record` objects."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        _apply_pragmas(self._conn)
        self._create_schema()

    def _create_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                record_id      TEXT PRIMARY KEY,
                site_id        TEXT NOT NULL,
                task_id        TEXT NOT NULL,
                artifact_id    TEXT,
                schema_id      TEXT NOT NULL,
                schema_version TEXT NOT NULL,
                entity_key     TEXT NOT NULL,
                content_hash   TEXT NOT NULL,
                data           TEXT NOT NULL,
                extracted_at   TEXT NOT NULL,
                pool           TEXT NOT NULL DEFAULT 'default',
                archetype      TEXT NOT NULL DEFAULT 'snapshot'
            );
            """
        )
        cur.close()
        # Legacy DBs lack pool/archetype columns: migrate BEFORE indexing them.
        self._migrate_metadata_columns()
        cur = self._conn.cursor()
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_site_entity "
            "ON records(site_id, entity_key, extracted_at);"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_site ON records(site_id);"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_site_pool_archetype "
            "ON records(site_id, pool, archetype, extracted_at);"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_records_pool_archetype "
            "ON records(pool, archetype, extracted_at);"
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS entity_latest (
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
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_latest_site_entity "
            "ON entity_latest(site_id, entity_key);"
        )
        cur.close()
        self._backfill_entity_latest()

    def _migrate_metadata_columns(self) -> None:
        """Idempotently add ``pool``/``archetype`` to legacy DBs and backfill.

        Existing rows are never dropped or rewritten when both columns already
        exist. When a column is added by this migration, existing rows are
        backfilled from their ``(site_id, schema_id)`` defaults.
        """
        cur = self._conn.cursor()
        try:
            cur.execute("PRAGMA table_info(records);")
            columns = {str(row["name"]) for row in cur.fetchall()}
            added_pool = "pool" not in columns
            added_archetype = "archetype" not in columns
            if added_pool:
                cur.execute(
                    f"ALTER TABLE records ADD COLUMN pool TEXT NOT NULL "
                    f"DEFAULT '{DEFAULT_POOL}';"
                )
            if added_archetype:
                cur.execute(
                    f"ALTER TABLE records ADD COLUMN archetype TEXT NOT NULL "
                    f"DEFAULT '{DEFAULT_ARCHETYPE}';"
                )
            if added_pool or added_archetype:
                cur.execute("SELECT record_id, site_id, schema_id FROM records;")
                rows = cur.fetchall()
                for row in rows:
                    updates: list[str] = []
                    params: list[Any] = []
                    if added_pool:
                        updates.append("pool = ?")
                        params.append(
                            resolve_pool(
                                schema_id=row["schema_id"], site_id=row["site_id"]
                            )
                        )
                    if added_archetype:
                        updates.append("archetype = ?")
                        params.append(resolve_archetype(schema_id=row["schema_id"]))
                    params.append(row["record_id"])
                    cur.execute(
                        f"UPDATE records SET {', '.join(updates)} "
                        "WHERE record_id = ?;",
                        params,
                    )
            else:
                # Repair any legacy blank values without touching explicit ones.
                cur.execute(
                    "UPDATE records SET pool = ? WHERE pool IS NULL OR pool = '';",
                    (DEFAULT_POOL,),
                )
                cur.execute(
                    "UPDATE records SET archetype = ? "
                    "WHERE archetype IS NULL OR archetype = '';",
                    (DEFAULT_ARCHETYPE,),
                )
        finally:
            cur.close()

    def _backfill_entity_latest(self) -> None:
        """One-time backfill from legacy ``records`` when ``entity_latest`` is empty."""
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute("SELECT COUNT(*) AS c FROM entity_latest;")
            anchors = int(cur.fetchone()["c"])
            if anchors == 0:
                cur.execute("SELECT COUNT(*) AS c FROM records;")
                records_count = int(cur.fetchone()["c"])
                if records_count > 0:
                    cur.execute(
                        """
                        INSERT INTO entity_latest (
                            site_id, schema_id, entity_key, record_id,
                            content_hash, extracted_at, updated_at
                        )
                        SELECT site_id, schema_id, entity_key, record_id,
                               content_hash, extracted_at, extracted_at
                        FROM (
                            SELECT site_id, schema_id, entity_key, record_id,
                                   content_hash, extracted_at,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY site_id, schema_id, entity_key
                                       ORDER BY extracted_at DESC, record_id DESC
                                   ) AS rn
                            FROM records
                        )
                        WHERE rn = 1;
                        """
                    )
            cur.execute("COMMIT;")
        except Exception:
            try:
                cur.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            cur.close()

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> Record:
        return Record(
            record_id=row["record_id"],
            site_id=row["site_id"],
            task_id=row["task_id"],
            artifact_id=row["artifact_id"],
            schema_id=row["schema_id"],
            schema_version=row["schema_version"],
            entity_key=row["entity_key"],
            content_hash=row["content_hash"],
            data=json.loads(row["data"]),
            extracted_at=_parse_dt(row["extracted_at"]),
            pool=row["pool"],
            archetype=row["archetype"],
        )

    def save(
        self,
        record: Record,
        *,
        now: datetime | None = None,
        pool: str | None = None,
        archetype: str | None = None,
    ) -> None:
        """Atomically upsert ``record`` and its ``entity_latest`` anchor.

        ``pool`` / ``archetype`` override the record's own fields; when neither
        is provided the generic schema/site defaults are resolved so every row
        always lands with concrete metadata.
        """
        ts_iso = _iso(now) if now is not None else _iso(record.extracted_at)
        resolved_pool = (
            pool
            or record.pool
            or resolve_pool(schema_id=record.schema_id, site_id=record.site_id)
        )
        resolved_archetype = (
            archetype
            or record.archetype
            or resolve_archetype(schema_id=record.schema_id)
        )
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute(
                """
                INSERT INTO records (
                    record_id, site_id, task_id, artifact_id, schema_id,
                    schema_version, entity_key, content_hash, data, extracted_at,
                    pool, archetype
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    site_id = excluded.site_id,
                    task_id = excluded.task_id,
                    artifact_id = excluded.artifact_id,
                    schema_id = excluded.schema_id,
                    schema_version = excluded.schema_version,
                    entity_key = excluded.entity_key,
                    content_hash = excluded.content_hash,
                    data = excluded.data,
                    extracted_at = excluded.extracted_at,
                    pool = excluded.pool,
                    archetype = excluded.archetype
                """,
                (
                    record.record_id,
                    record.site_id,
                    record.task_id,
                    record.artifact_id,
                    record.schema_id,
                    record.schema_version,
                    record.entity_key,
                    record.content_hash,
                    json.dumps(record.data, ensure_ascii=False),
                    _iso(record.extracted_at),
                    resolved_pool,
                    resolved_archetype,
                ),
            )
            cur.execute(
                """
                INSERT INTO entity_latest (
                    site_id, schema_id, entity_key, record_id,
                    content_hash, extracted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(site_id, schema_id, entity_key) DO UPDATE SET
                    record_id = excluded.record_id,
                    content_hash = excluded.content_hash,
                    extracted_at = excluded.extracted_at,
                    updated_at = excluded.updated_at
                """,
                (
                    record.site_id,
                    record.schema_id,
                    record.entity_key,
                    record.record_id,
                    record.content_hash,
                    _iso(record.extracted_at),
                    ts_iso,
                ),
            )
            cur.execute("COMMIT;")
        except Exception:
            try:
                cur.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            cur.close()

    @staticmethod
    def _row_to_anchor(row: sqlite3.Row) -> EntityLatest:
        return EntityLatest(
            site_id=row["site_id"],
            schema_id=row["schema_id"],
            entity_key=row["entity_key"],
            record_id=row["record_id"],
            content_hash=row["content_hash"],
            extracted_at=_parse_dt(row["extracted_at"]),
            updated_at=_parse_dt(row["updated_at"]),
        )

    def get_entity_latest(
        self, site_id: str, schema_id: str, entity_key: str
    ) -> EntityLatest | None:
        """Exact anchor lookup by ``(site_id, schema_id, entity_key)``."""
        cur = self._conn.cursor()
        try:
            cur.execute(
                "SELECT * FROM entity_latest "
                "WHERE site_id = ? AND schema_id = ? AND entity_key = ? LIMIT 1;",
                (site_id, schema_id, entity_key),
            )
            row = cur.fetchone()
            return self._row_to_anchor(row) if row is not None else None
        finally:
            cur.close()

    def latest_anchor(
        self, site_id: str, entity_key: str, schema_id: str | None = None
    ) -> EntityLatest | None:
        """Return the latest permanent anchor for ``(site_id, entity_key)``.

        Works even when all historical rows for that entity have been removed
        from ``records`` (archived to cold storage or pruned).
        """
        cur = self._conn.cursor()
        try:
            if schema_id is not None:
                cur.execute(
                    "SELECT * FROM entity_latest "
                    "WHERE site_id = ? AND schema_id = ? AND entity_key = ? LIMIT 1;",
                    (site_id, schema_id, entity_key),
                )
            else:
                cur.execute(
                    "SELECT * FROM entity_latest "
                    "WHERE site_id = ? AND entity_key = ? "
                    "ORDER BY extracted_at DESC, updated_at DESC LIMIT 1;",
                    (site_id, entity_key),
                )
            row = cur.fetchone()
            return self._row_to_anchor(row) if row is not None else None
        finally:
            cur.close()

    def list_entity_latest(
        self,
        site_id: str | None = None,
        schema_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[EntityLatest]:
        """List permanent anchors with optional site/schema filters."""
        query = "SELECT * FROM entity_latest"
        clauses: list[str] = []
        params: list[Any] = []
        if site_id is not None:
            clauses.append("site_id = ?")
            params.append(site_id)
        if schema_id is not None:
            clauses.append("schema_id = ?")
            params.append(schema_id)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY updated_at DESC, entity_key ASC LIMIT ? OFFSET ?;"
        params.extend([limit, offset])
        cur = self._conn.cursor()
        try:
            cur.execute(query, params)
            return [self._row_to_anchor(r) for r in cur.fetchall()]
        finally:
            cur.close()

    def latest(self, site_id: str, entity_key: str) -> Record | None:
        cur = self._conn.cursor()
        try:
            cur.execute(
                "SELECT * FROM records "
                "WHERE site_id = ? AND entity_key = ? "
                "ORDER BY extracted_at DESC, record_id DESC LIMIT 1;",
                (site_id, entity_key),
            )
            row = cur.fetchone()
            return self._row_to_record(row) if row is not None else None
        finally:
            cur.close()

    def list_by_site(self, site_id: str, limit: int = 100, offset: int = 0) -> list[Record]:
        cur = self._conn.cursor()
        try:
            cur.execute(
                "SELECT * FROM records WHERE site_id = ? "
                "ORDER BY extracted_at DESC, record_id DESC LIMIT ? OFFSET ?;",
                (site_id, limit, offset),
            )
            return [self._row_to_record(r) for r in cur.fetchall()]
        finally:
            cur.close()

class EventStore:
    """Append-only, read-query event ledger (audit only — never schedules)."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        _apply_pragmas(self._conn)
        self._create_schema()

    def _create_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                event_id   TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                severity   TEXT NOT NULL,
                site_id    TEXT NOT NULL,
                task_id    TEXT,
                message    TEXT NOT NULL,
                metadata   TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_site "
            "ON events(site_id, created_at);"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_type "
            "ON events(event_type, created_at);"
        )
        cur.close()

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> Event:
        return Event(
            event_id=row["event_id"],
            event_type=row["event_type"],  # type: ignore[arg-type]
            severity=row["severity"],  # type: ignore[arg-type]
            site_id=row["site_id"],
            task_id=row["task_id"],
            message=row["message"],
            metadata=json.loads(row["metadata"]),
            created_at=_parse_dt(row["created_at"]),
        )

    def append(self, event: Event) -> None:
        cur = self._conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO events (
                    event_id, event_type, severity, site_id, task_id,
                    message, metadata, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.event_type,
                    event.severity,
                    event.site_id,
                    event.task_id,
                    event.message,
                    json.dumps(event.metadata, ensure_ascii=False),
                    _iso(event.created_at),
                ),
            )
        finally:
            cur.close()

    def query(
        self,
        event_type: str | None = None,
        site_id: str | None = None,
        task_id: str | None = None,
        severity: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Event]:
        query = "SELECT * FROM events"
        clauses: list[str] = []
        params: list[Any] = []
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if site_id is not None:
            clauses.append("site_id = ?")
            params.append(site_id)
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if severity is not None:
            clauses.append("severity = ?")
            params.append(severity)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at ASC, event_id ASC LIMIT ? OFFSET ?;"
        params.extend([limit, offset])
        cur = self._conn.cursor()
        try:
            cur.execute(query, params)
            return [self._row_to_event(r) for r in cur.fetchall()]
        finally:
            cur.close()

