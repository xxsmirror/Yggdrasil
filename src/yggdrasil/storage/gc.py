"""Space observability and lifecycle garbage collection engine.

Pure Python functions (no Typer dependency) so both ``ygg storage ...`` and a
future ``ygg ui`` can call them directly:

* :func:`collect_storage_stats` — read-only layer/DB/table/distribution stats.
* :func:`run_storage_gc` — tiered snapshot TTL, hard byte quota eviction,
  succeeded-task & old-event cleanup, and SQLite space reclamation.

All operations accept ``now`` for deterministic tests. ``dry_run=True`` opens
SQLite strictly read-only and never unlinks or vacuums anything.
"""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from yggdrasil.storage.artifact_store import (
    META_SUFFIX,
    PARTS_DIR_NAME,
    RETENTION_DIAGNOSTIC,
    RETENTION_NORMAL,
    ArtifactStore,
)
from yggdrasil.storage.lock import maintenance_lock
from yggdrasil.storage.manifest import load_manifest, manifest_path
from yggdrasil.storage.policy import StoragePolicy

LAYERS = ("db", "lake", "artifacts", "media")


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_bytes(size: int) -> str:
    """Human-readable binary size (e.g. ``12.34 MiB``)."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{size} B"


@dataclass
class LayerStats:
    """File/byte and SQLite row statistics for one storage layer."""

    file_count: int = 0
    byte_size: int = 0
    tables: dict[str, int] = field(default_factory=dict)
    by_site: dict[str, int] = field(default_factory=dict)
    by_schema: dict[str, int] = field(default_factory=dict)
    by_retention: dict[str, int] = field(default_factory=dict)


@dataclass
class StorageStats:
    """Snapshot of disk usage and record counts under ``data_dir``."""

    data_dir: str
    layers: dict[str, LayerStats] = field(default_factory=dict)
    lake_info: dict[str, Any] = field(default_factory=dict)

    @property
    def total_files(self) -> int:
        return sum(layer.file_count for layer in self.layers.values())

    @property
    def total_bytes(self) -> int:
        return sum(layer.byte_size for layer in self.layers.values())

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["total_files"] = self.total_files
        data["total_bytes"] = self.total_bytes
        return data


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite DB strictly read-only without creating files.

    Callers MUST verify ``db_path`` exists first. Uses SQLite URI read-only
    mode plus ``PRAGMA query_only = ON`` so no schema migration or write can
    ever run. When no active ``-wal`` sidecar exists, ``immutable=1`` is added
    so SQLite does not create fresh ``-shm``/``-wal`` files merely to read a
    checkpointed WAL-mode database.
    """
    if not db_path.is_file():
        raise FileNotFoundError(str(db_path))
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    if not db_path.with_name(db_path.name + "-wal").is_file():
        uri += "&immutable=1"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name;"
    ).fetchall()
    return [str(r[0]) for r in rows]


def _collect_db_stats(root: Path, stats: LayerStats) -> None:
    seen: set[Path] = set()
    disk_files: list[Path] = []
    db_files: list[Path] = []

    db_dir = root / "db"
    if db_dir.is_dir():
        for p in sorted(db_dir.rglob("*")):
            if p.is_file():
                disk_files.append(p)
                if p.suffix == ".db" and p not in seen:
                    seen.add(p)
                    db_files.append(p)
    for p in sorted(root.glob("*.db*")):
        if p.is_file():
            disk_files.append(p)
            if p.suffix == ".db" and p not in seen:
                seen.add(p)
                db_files.append(p)

    stats.file_count = len(disk_files)
    stats.byte_size = sum(p.stat().st_size for p in disk_files if p.exists())

    for db_path in db_files:
        try:
            conn = _connect_readonly(db_path)
        except (sqlite3.Error, OSError):
            continue
        try:
            names = _table_names(conn)
            for table in names:
                qtable = _quote_ident(table)
                count = int(conn.execute(f"SELECT COUNT(*) FROM {qtable}").fetchone()[0])
                stats.tables[table] = stats.tables.get(table, 0) + count
            if "records" in names:
                cols = {
                    str(r[1])
                    for r in conn.execute('PRAGMA table_info("records");').fetchall()
                }
                if "site_id" in cols:
                    for sid, cnt in conn.execute(
                        "SELECT site_id, COUNT(*) FROM records "
                        "GROUP BY site_id ORDER BY site_id;"
                    ).fetchall():
                        key = str(sid)
                        stats.by_site[key] = stats.by_site.get(key, 0) + int(cnt)
                if "schema_id" in cols:
                    for schema, cnt in conn.execute(
                        "SELECT schema_id, COUNT(*) FROM records "
                        "GROUP BY schema_id ORDER BY schema_id;"
                    ).fetchall():
                        key = str(schema)
                        stats.by_schema[key] = stats.by_schema.get(key, 0) + int(cnt)
        finally:
            conn.close()


def _collect_dir_stats(
    root: Path,
    layer: str,
    stats: LayerStats,
    artifact_store: ArtifactStore | None = None,
) -> None:
    layer_dir = root / layer
    if not layer_dir.is_dir():
        return
    for p in sorted(layer_dir.rglob("*")):
        if not p.is_file():
            continue
        if layer == "artifacts" and p.name.endswith(META_SUFFIX):
            # Sidecar metadata travels with its snapshot, never counted separately.
            continue
        size = p.stat().st_size
        stats.file_count += 1
        stats.byte_size += size
        if layer == "artifacts" and artifact_store is not None:
            rel = p.relative_to(layer_dir)
            if rel.parts:
                site_key = rel.parts[0]
                stats.by_site[site_key] = stats.by_site.get(site_key, 0) + 1
            cls = artifact_store.get_retention_class(p)
            stats.by_retention[cls] = stats.by_retention.get(cls, 0) + 1


def _collect_lake_manifest_info(root: Path) -> dict[str, Any]:
    """Summarize ``lake/manifest.json`` watermarks, batches and sub-layer sizes."""
    if not manifest_path(root).is_file():
        return {}
    manifest = load_manifest(root)
    watermarks: dict[str, str | None] = {}
    batch_count = 0
    batch_rows = 0
    for schema_id, entry in sorted((manifest.get("watermarks") or {}).items()):
        watermarks[str(schema_id)] = entry.get("archived_before_utc")
        batches = entry.get("batches") or []
        batch_count += len(batches)
        batch_rows += sum(int(b.get("rows") or 0) for b in batches)

    entity_files = 0
    entity_bytes = 0
    entities_dir = root / "lake" / "entities"
    if entities_dir.is_dir():
        for p in entities_dir.rglob("*.parquet"):
            if p.is_file():
                entity_files += 1
                entity_bytes += p.stat().st_size

    rollup_files = 0
    rollup_bytes = 0
    rollups_dir = root / "lake" / "rollups"
    if rollups_dir.is_dir():
        for p in rollups_dir.rglob("*.parquet"):
            if p.is_file():
                rollup_files += 1
                rollup_bytes += p.stat().st_size

    return {
        "manifest_exists": True,
        "watermarks": watermarks,
        "batch_count": batch_count,
        "batch_rows": batch_rows,
        "entity_files": entity_files,
        "entity_bytes": entity_bytes,
        "rollup_files": rollup_files,
        "rollup_bytes": rollup_bytes,
    }


def collect_storage_stats(data_dir: str | Path) -> StorageStats:
    """Collect read-only usage stats for ``db``, ``lake``, ``artifacts``, ``media``.

    Recognizes both root-level SQLite DBs (``<data_dir>/tasks.db`` etc.) and a
    ``<data_dir>/db/`` folder. ``by_site`` / ``by_schema`` on the ``db`` layer
    report ``records`` row distribution; on ``artifacts`` they report snapshot
    file distribution by top-level ``site_id`` folder. When ``lake/manifest.json``
    exists, ``lake_info`` exposes cold watermarks, batch counts and entity/rollup sizes.
    """
    root = Path(data_dir)
    store = ArtifactStore(root / "artifacts")
    layers: dict[str, LayerStats] = {}
    for layer in LAYERS:
        ls = LayerStats()
        if layer == "db":
            _collect_db_stats(root, ls)
        else:
            _collect_dir_stats(root, layer, ls, store)
        layers[layer] = ls
    return StorageStats(
        data_dir=str(root),
        layers=layers,
        lake_info=_collect_lake_manifest_info(root),
    )


@dataclass
class GCReport:
    """Detailed report returned by :func:`run_storage_gc`.

    In ``dry_run`` mode all counts/bytes describe what *would* be reclaimed
    and no file or row is actually deleted.
    """

    dry_run: bool = False
    ttl_artifacts_deleted: int = 0
    ttl_bytes_freed: int = 0
    quota_artifacts_evicted: int = 0
    quota_bytes_evicted: int = 0
    orphan_parts_deleted: int = 0
    orphan_part_bytes_freed: int = 0
    tasks_deleted: int = 0
    events_deleted: int = 0
    db_bytes_reclaimed: int = 0
    deleted_paths: list[str] = field(default_factory=list)
    vacuumed_dbs: list[str] = field(default_factory=list)
    vacuum_errors: list[str] = field(default_factory=list)

    @property
    def files_deleted(self) -> int:
        return (
            self.ttl_artifacts_deleted
            + self.quota_artifacts_evicted
            + self.orphan_parts_deleted
        )

    @property
    def artifacts_bytes_freed(self) -> int:
        return (
            self.ttl_bytes_freed
            + self.quota_bytes_evicted
            + self.orphan_part_bytes_freed
        )

    @property
    def rows_deleted(self) -> int:
        return self.tasks_deleted + self.events_deleted

    @property
    def bytes_freed(self) -> int:
        return self.artifacts_bytes_freed + self.db_bytes_reclaimed

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.update(
            {
                "files_deleted": self.files_deleted,
                "artifacts_bytes_freed": self.artifacts_bytes_freed,
                "rows_deleted": self.rows_deleted,
                "bytes_freed": self.bytes_freed,
            }
        )
        return data


def _snapshot_mtime(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def _delete_snapshot_file(path: Path) -> None:
    meta = ArtifactStore.meta_path_for(path)
    path.unlink(missing_ok=True)
    meta.unlink(missing_ok=True)


def _gc_artifacts(
    root: Path, pol: StoragePolicy, ts: datetime, dry_run: bool, report: GCReport
) -> None:
    artifacts_root = root / "artifacts"
    if not artifacts_root.is_dir():
        return
    store = ArtifactStore(artifacts_root)
    normal_cutoff = ts - timedelta(days=pol.normal_artifact_ttl_days)
    diag_cutoff = ts - timedelta(days=pol.diagnostic_artifact_ttl_days)

    # (path, size, mtime, retention_class)
    entries: list[tuple[Path, int, datetime, str]] = []
    for p in sorted(artifacts_root.rglob("*")):
        if not p.is_file() or p.name.endswith(META_SUFFIX):
            continue
        rel_parts = p.relative_to(artifacts_root).parts
        if rel_parts and rel_parts[0] == PARTS_DIR_NAME:
            # In-flight/resumable .part files are handled by _gc_orphan_parts
            # with a dedicated cooldown so active downloads are never evicted.
            continue
        st = p.stat()
        entries.append(
            (p, st.st_size, _snapshot_mtime(p), store.get_retention_class(p))
        )

    to_delete: set[Path] = set()
    remaining: list[tuple[Path, int, datetime, str]] = []
    for p, size, mtime, cls in entries:
        cutoff = diag_cutoff if cls == RETENTION_DIAGNOSTIC else normal_cutoff
        if mtime < cutoff:
            to_delete.add(p)
            report.ttl_artifacts_deleted += 1
            report.ttl_bytes_freed += size
            report.deleted_paths.append(p.relative_to(root).as_posix())
        else:
            remaining.append((p, size, mtime, cls))

    # Hard byte quota: evict normal snapshots oldest-first (diagnostic protected).
    total_remaining_bytes = sum(size for _, size, _, _ in remaining)
    normal_candidates = sorted(
        (e for e in remaining if e[3] == RETENTION_NORMAL),
        key=lambda e: (e[2], e[0].as_posix()),
    )
    for p, size, _, _ in normal_candidates:
        if total_remaining_bytes <= pol.artifact_max_bytes:
            break
        total_remaining_bytes -= size
        to_delete.add(p)
        report.quota_artifacts_evicted += 1
        report.quota_bytes_evicted += size
        report.deleted_paths.append(p.relative_to(root).as_posix())

    if not dry_run:
        for p in sorted(to_delete):
            _delete_snapshot_file(p)
        # Prune empty date/hash directories left behind (best-effort).
        dirs = sorted(
            (d for d in artifacts_root.rglob("*") if d.is_dir()),
            key=lambda d: len(d.parts),
            reverse=True,
        )
        for d in dirs:
            try:
                d.rmdir()
            except OSError:
                pass  # non-empty directory -> expected, keep


def _gc_orphan_parts(
    root: Path, pol: StoragePolicy, ts: datetime, dry_run: bool, report: GCReport
) -> None:
    """Remove orphaned ``.part`` files older than the cooldown threshold.

    Active downloads keep updating the part file mtime; only files untouched
    for at least ``orphan_part_ttl_hours`` are considered abandoned.
    """
    parts_dir = root / "artifacts" / PARTS_DIR_NAME
    if not parts_dir.is_dir():
        return
    cutoff = ts - timedelta(hours=pol.orphan_part_ttl_hours)
    for p in sorted(parts_dir.rglob("*.part")):
        if not p.is_file():
            continue
        try:
            st = p.stat()
            mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC)
        except OSError:
            continue
        if mtime >= cutoff:
            continue  # still within cooldown (likely an active download)
        report.orphan_parts_deleted += 1
        report.orphan_part_bytes_freed += st.st_size
        report.deleted_paths.append(p.relative_to(root).as_posix())
        if not dry_run:
            p.unlink(missing_ok=True)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1;",
        (table,),
    ).fetchone()
    return row is not None


def _gc_single_db(
    db_path: Path,
    *,
    table: str,
    where_sql: str,
    cutoff_iso: str,
    dry_run: bool,
) -> tuple[int, int, str | None]:
    """Delete expired rows and reclaim space.

    Returns ``(deleted_rows, bytes_reclaimed, vacuum_error_or_none)``.
    """
    if dry_run:
        if not db_path.is_file():
            return 0, 0, None
        conn = _connect_readonly(db_path)
        try:
            if not _table_exists(conn, table):
                return 0, 0, None
            row = conn.execute(
                f"SELECT COUNT(*) FROM {_quote_ident(table)} WHERE {where_sql}",
                (cutoff_iso,),
            ).fetchone()
            return int(row[0]), 0, None
        finally:
            conn.close()

    size_before = db_path.stat().st_size
    vacuum_error: str | None = None
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout = 5000;")
        if not _table_exists(conn, table):
            return 0, 0, None
        cur = conn.cursor()
        cur.execute(
            f"DELETE FROM {_quote_ident(table)} WHERE {where_sql}", (cutoff_iso,)
        )
        deleted = max(cur.rowcount, 0)
        cur.close()
        if deleted > 0:
            conn.execute("PRAGMA incremental_vacuum;")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            try:
                conn.execute("VACUUM;")
            except sqlite3.Error as exc:
                # incremental_vacuum + checkpoint already ran; record the error.
                vacuum_error = f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()

    size_after = db_path.stat().st_size if db_path.exists() else 0
    reclaimed = max(0, size_before - size_after)
    return deleted, reclaimed, vacuum_error


def run_storage_gc(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> GCReport:
    """Execute storage GC under the maintenance lock (skipped when ``dry_run=True``)."""
    root = Path(data_dir)
    guard = maintenance_lock(root) if not dry_run else nullcontext()
    with guard:
        return _run_storage_gc_impl(root, policy, dry_run=dry_run, now=now)


def _run_storage_gc_impl(
    data_dir: str | Path,
    policy: StoragePolicy | None = None,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> GCReport:
    """Execute snapshot TTL / quota eviction, DB row TTL cleanup and vacuum.

    1. Delete expired ``normal`` (> ``normal_artifact_ttl_days``) and
       ``diagnostic`` (> ``diagnostic_artifact_ttl_days``) snapshots.
    2. If total remaining snapshot bytes still exceed ``artifact_max_bytes``,
       evict ``normal`` snapshots oldest-first until under the cap.
    3. Delete ``succeeded`` tasks older than ``succeeded_task_ttl_days`` in
       ``tasks.db`` (never failed or active tasks) and old ``events`` in
       ``events.db`` older than ``event_ttl_days``.
    4. Reclaim SQLite space on databases that lost rows.
    """
    root = Path(data_dir)
    pol = policy or StoragePolicy()
    ts = _to_utc(now)
    report = GCReport(dry_run=dry_run)

    _gc_artifacts(root, pol, ts, dry_run, report)
    _gc_orphan_parts(root, pol, ts, dry_run, report)

    task_cutoff = (ts - timedelta(days=pol.succeeded_task_ttl_days)).isoformat()
    event_cutoff = (ts - timedelta(days=pol.event_ttl_days)).isoformat()

    for sub in (root / "tasks.db", root / "db" / "tasks.db"):
        if sub.is_file():
            deleted, reclaimed, vacuum_error = _gc_single_db(
                sub,
                table="tasks",
                where_sql="status = 'succeeded' AND updated_at < ?",
                cutoff_iso=task_cutoff,
                dry_run=dry_run,
            )
            report.tasks_deleted += deleted
            report.db_bytes_reclaimed += reclaimed
            if not dry_run and deleted > 0:
                report.vacuumed_dbs.append(str(sub))
            if vacuum_error:
                report.vacuum_errors.append(f"{sub}: {vacuum_error}")

    for sub in (root / "events.db", root / "db" / "events.db"):
        if sub.is_file():
            deleted, reclaimed, vacuum_error = _gc_single_db(
                sub,
                table="events",
                where_sql="created_at < ?",
                cutoff_iso=event_cutoff,
                dry_run=dry_run,
            )
            report.events_deleted += deleted
            report.db_bytes_reclaimed += reclaimed
            if not dry_run and deleted > 0:
                report.vacuumed_dbs.append(str(sub))
            if vacuum_error:
                report.vacuum_errors.append(f"{sub}: {vacuum_error}")

    return report
