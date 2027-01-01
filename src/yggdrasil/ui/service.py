"""Pure-Python service layer for the local web console.

Zero FastAPI/uvicorn imports live here so the service functions can be reused
and tested directly. Every capability delegates to the existing storage and
runtime building blocks; read-only endpoints open SQLite with
``PRAGMA query_only = ON`` and never create databases or leave ``-wal`` files.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from yggdrasil.contracts.archetype import TEST_TARGET_POOL, resolve_pool
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_manifest
from yggdrasil.runtime.runner import run_worker_pool
from yggdrasil.runtime.scheduler import tick as scheduler_tick
from yggdrasil.runtime.site_test import resolve_action_target, run_site_test
from yggdrasil.storage.gc import collect_storage_stats, format_bytes, run_storage_gc
from yggdrasil.storage.lock import MaintenanceLockError
from yggdrasil.storage.policy import StoragePolicy
from yggdrasil.storage.task_store import TaskStore

BUDGET_BYTES = 30 * 1024**3
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

_TASK_STATUSES = (
    "pending",
    "leased",
    "retry_wait",
    "succeeded",
    "dead_letter",
    "cancelled",
)

# Module-level guard preventing concurrent full-site collection runs.
_COLLECT_LOCK = threading.Lock()
# Per-site background run guard + last-run status (prevents duplicate clicks).
_SITE_RUNS_LOCK = threading.Lock()
_SITE_RUNS: dict[str, dict[str, Any]] = {}


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite DB strictly read-only without creating files.

    Uses URI read-only mode plus ``PRAGMA query_only = ON``. When no active
    ``-wal`` sidecar exists, ``immutable=1`` prevents SQLite from creating
    fresh ``-shm``/``-wal`` files just to read a checkpointed WAL-mode DB.
    """
    if not db_path.is_file():
        raise FileNotFoundError(str(db_path))
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    if not db_path.with_name(db_path.name + "-wal").is_file():
        uri += "&immutable=1"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _find_db(data_dir: Path, filename: str) -> Path | None:
    for candidate in (data_dir / filename, data_dir / "db" / filename):
        if candidate.is_file():
            return candidate
    return None


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1;",
        (table,),
    ).fetchone()
    return row is not None


def _extract_fields(data: dict[str, Any], entity_key: str, extracted_at: str) -> dict[str, Any]:
    """Flatten ``Record.data`` into the ranking-browser column shape."""
    tags = data.get("tags")
    if tags is None:
        norm_tags: list[Any] = []
    elif isinstance(tags, list):
        norm_tags = tags
    else:
        norm_tags = [tags]
    title = data.get("title")
    if title is None:
        title = data.get("name")
    url = data.get("url")
    if url is None:
        url = data.get("source_url")
    summary = data.get("summary")
    content_markdown = data.get("content_markdown")
    extracted_text = data.get("extracted_text")
    sha256 = data.get("sha256")
    section_path = data.get("section_path")
    return {
        "entity_key": entity_key,
        "board": data.get("board"),
        "rank": data.get("rank"),
        "title": title,
        "url": url,
        "metric_name": data.get("metric_name"),
        "metric_value": data.get("metric_value"),
        "summary": summary,
        "tags": norm_tags,
        "extracted_at": extracted_at,
        "domain_tag": data.get("domain_tag"),
        "word_count": data.get("word_count"),
        "published_at": data.get("published_at"),
        "author": data.get("author"),
        "section_path": section_path if isinstance(section_path, list) else [],
        "mime_type": data.get("mime_type"),
        "file_size": data.get("file_size"),
        "sha256": sha256,
        "sha256_short": str(sha256)[:12] if sha256 else None,
        "local_path": data.get("local_path"),
        "has_extracted_text": bool(extracted_text),
        "content_chars": len(content_markdown) if isinstance(content_markdown, str) else None,
    }


def list_sites(
    sites_dir: str | Path, *, include_test_targets: bool = False
) -> list[dict[str, Any]]:
    """Return manifest summaries for all valid non-underscore site plugins.

    ``pool == "test_targets"`` sites (``target_*`` acceptance ranges) are hidden
    by default so the console stays focused on real business pools.
    """
    root = Path(sites_dir)
    out: list[dict[str, Any]] = []
    if not root.is_dir():
        return out
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("_"):
            continue
        if not (entry / "manifest.yaml").is_file():
            continue
        try:
            m = load_manifest(root, entry.name)
        except Exception:  # noqa: BLE001 - skip invalid plugins without failing UI
            continue
        effective_pool = m.pool
        if effective_pool == "default" and m.site_id.startswith("target_"):
            effective_pool = resolve_pool(site_id=m.site_id)
        if effective_pool == TEST_TARGET_POOL and not include_test_targets:
            continue
        actions: list[str] = []
        action_workers: dict[str, str] = {}
        action_urls: dict[str, str] = {}
        for s in m.schedules:
            if s.action not in actions:
                actions.append(s.action)
            action_workers.setdefault(s.action, s.worker)
            if s.target_url:
                action_urls.setdefault(s.action, s.target_url)
        if not actions and m.export.entry_action not in actions:
            actions.append(m.export.entry_action)
        default_action = m.schedules[0].action if m.schedules else m.export.entry_action
        if default_action not in actions:
            actions.insert(0, default_action)
        entry_worker = m.export.entry_worker or (m.workers[0] if m.workers else "watch")
        for action in actions:
            action_workers.setdefault(action, entry_worker)
        out.append(
            {
                "site_id": m.site_id,
                "name": m.name,
                "mode": m.mode,
                "proxy_mode": m.proxy_mode,
                "pool": effective_pool,
                "archetype": m.archetype_for(),
                "fetch_details": m.fetch_details,
                "requests_per_minute": m.rate_limit.requests_per_minute,
                "max_concurrency": m.rate_limit.max_concurrency,
                "workers": list(m.workers),
                "schedules": [
                    {
                        "action": s.action,
                        "worker": s.worker,
                        "interval_seconds": s.interval_seconds,
                        "enabled": s.enabled,
                    }
                    for s in m.schedules
                ],
                "actions": actions,
                "action_workers": action_workers,
                "action_urls": action_urls,
                "default_action": default_action,
                "export_entry_worker": entry_worker,
            }
        )
    return out


def test_site(
    site_id: str,
    action: str | None = None,
    *,
    sites_dir: str | Path = "sites",
    data_dir: str | Path = ".ygg_data",
) -> dict[str, Any]:
    """Run an isolated single-site check via ``run_site_test`` (never touches prod DBs)."""
    started = time.perf_counter()
    try:
        report = run_site_test(
            site_id,
            action=action,
            sites_dir=Path(sites_dir),
            data_dir=Path(data_dir),
        )
    except Exception as exc:  # noqa: BLE001 - surfaced cleanly to the drawer
        elapsed = time.perf_counter() - started
        return {
            "ok": False,
            "site_id": site_id,
            "action": action or "",
            "worker_type": None,
            "proxy_mode": None,
            "status": "error",
            "elapsed_seconds": elapsed,
            "record_count": 0,
            "preview": [],
            "records": [],
            "artifact_paths": [],
            "debug_path": None,
            "error": f"{type(exc).__name__}: {exc}",
        }

    preview: list[dict[str, Any]] = []
    for r in report.records[:5]:
        item = _extract_fields(r.data if isinstance(r.data, dict) else {}, r.entity_key, r.extracted_at.isoformat())
        item["schema_id"] = r.schema_id
        preview.append(item)

    paths = [str(p) for p in report.artifact_paths]
    return {
        "ok": report.ok,
        "site_id": report.site_id,
        "action": report.action,
        "worker_type": report.worker_type,
        "proxy_mode": report.proxy_mode,
        "status": report.status,
        "elapsed_seconds": report.elapsed_seconds,
        "record_count": len(report.records),
        "preview": preview,
        "records": preview,
        "artifact_paths": paths,
        "debug_path": str(report.debug_path) if report.debug_path is not None else None,
        "error": report.error,
    }


_POOL_FALLBACK_SQL = (
    "CASE WHEN site_id LIKE 'target_%' THEN 'test_targets' "
    "WHEN schema_id IN ('ranking.item','ranking.intraday','metric.tick') THEN 'daily_ranks' "
    "WHEN schema_id IN ('article.item','comment.item') THEN 'corpus' "
    "ELSE 'default' END"
)
_ARCHETYPE_FALLBACK_SQL = (
    "CASE WHEN schema_id IN ('article.item','comment.item') THEN 'document' "
    "WHEN schema_id = 'media.file' THEN 'asset' ELSE 'snapshot' END"
)


def _escape_like(term: str) -> str:
    """Escape SQL ``LIKE`` wildcards so user input matches literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _records_columns(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("PRAGMA table_info(records);").fetchall()
    return {str(r["name"]) for r in rows}


def _record_select_exprs(columns: set[str]) -> tuple[str, str]:
    pool_expr = "pool" if "pool" in columns else _POOL_FALLBACK_SQL
    archetype_expr = "archetype" if "archetype" in columns else _ARCHETYPE_FALLBACK_SQL
    return pool_expr, archetype_expr


def query_records(
    data_dir: str | Path,
    *,
    site_id: str | None = None,
    board: str | None = None,
    pool: str | None = None,
    archetype: str | None = None,
    q: str | None = None,
    limit: int = 15,
) -> dict[str, Any]:
    """Read hot-store records with site/board/pool/archetype/keyword filters.

    ``snapshot`` rows (leaderboards) are ordered by newest batch first and
    ``rank`` ascending (missing ranks last); other archetypes stay ordered by
    ingestion time descending.
    """
    limit = max(1, min(int(limit), 500))
    empty = {
        "records": [],
        "count": 0,
        "sites": [],
        "boards": [],
        "pools": [],
        "archetypes": [],
    }
    root = Path(data_dir)
    db_path = _find_db(root, "records.db")
    if db_path is None:
        return empty

    conn = _connect_readonly(db_path)
    try:
        if not _has_table(conn, "records"):
            return empty
        columns = _records_columns(conn)
        pool_expr, archetype_expr = _record_select_exprs(columns)
        sites = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT site_id FROM records WHERE site_id IS NOT NULL ORDER BY site_id;"
            ).fetchall()
        ]
        boards = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT json_extract(data, '$.board') FROM records "
                "WHERE json_extract(data, '$.board') IS NOT NULL "
                "AND json_extract(data, '$.board') != '' ORDER BY 1;"
            ).fetchall()
        ]
        pools = [
            str(r[0])
            for r in conn.execute(
                f"SELECT DISTINCT p FROM (SELECT {pool_expr} AS p FROM records) "
                "WHERE p IS NOT NULL AND p != '' ORDER BY 1;"
            ).fetchall()
        ]
        archetypes = [
            str(r[0])
            for r in conn.execute(
                f"SELECT DISTINCT a FROM (SELECT {archetype_expr} AS a FROM records) "
                "WHERE a IS NOT NULL AND a != '' ORDER BY 1;"
            ).fetchall()
        ]

        clauses: list[str] = []
        params: list[Any] = []
        if site_id:
            clauses.append("site_id = ?")
            params.append(site_id)
        if board:
            clauses.append("json_extract(data, '$.board') = ?")
            params.append(board)
        if pool:
            clauses.append(f"{pool_expr} = ?")
            params.append(pool)
        if archetype:
            clauses.append(f"{archetype_expr} = ?")
            params.append(archetype)
        if q and q.strip():
            like = f"%{_escape_like(q.strip())}%"
            clauses.append(
                "(entity_key LIKE ? ESCAPE '\\' "
                "OR COALESCE(json_extract(data, '$.title'), '') LIKE ? ESCAPE '\\' "
                "OR COALESCE(json_extract(data, '$.summary'), '') LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = conn.execute(
            "SELECT record_id, site_id, entity_key, data, extracted_at, schema_id, "
            f"{pool_expr} AS pool, {archetype_expr} AS archetype FROM records"
            f"{where} ORDER BY extracted_at DESC, "
            "CASE WHEN archetype = 'snapshot' THEN site_id ELSE '' END ASC, "
            "CASE WHEN archetype = 'snapshot' "
            "THEN COALESCE(json_extract(data, '$.board'), '') ELSE '' END ASC, "
            "CASE WHEN archetype = 'snapshot' "
            "AND json_extract(data, '$.rank') IS NULL THEN 1 ELSE 0 END ASC, "
            "CASE WHEN archetype = 'snapshot' "
            "THEN CAST(json_extract(data, '$.rank') AS INTEGER) ELSE 0 END ASC, "
            "record_id DESC LIMIT ?;",
            tuple(params),
        ).fetchall()
    finally:
        conn.close()

    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["data"])
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        item = _extract_fields(payload, str(row["entity_key"]), str(row["extracted_at"]))
        item["record_id"] = str(row["record_id"])
        item["site_id"] = str(row["site_id"])
        item["schema_id"] = str(row["schema_id"])
        item["pool"] = str(row["pool"])
        item["archetype"] = str(row["archetype"])
        items.append(item)
    return {
        "records": items,
        "count": len(items),
        "sites": sites,
        "boards": boards,
        "pools": pools,
        "archetypes": archetypes,
    }


def get_record_detail(data_dir: str | Path, record_id: str) -> dict[str, Any] | None:
    """Read one full record (including cleaned markdown) by ``record_id``."""
    db_path = _find_db(Path(data_dir), "records.db")
    if db_path is None:
        return None
    conn = _connect_readonly(db_path)
    try:
        if not _has_table(conn, "records"):
            return None
        columns = _records_columns(conn)
        pool_expr, archetype_expr = _record_select_exprs(columns)
        row = conn.execute(
            "SELECT record_id, site_id, entity_key, data, extracted_at, schema_id, "
            f"{pool_expr} AS pool, {archetype_expr} AS archetype FROM records "
            "WHERE record_id = ? LIMIT 1;",
            (record_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        payload = json.loads(row["data"])
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    item = _extract_fields(payload, str(row["entity_key"]), str(row["extracted_at"]))
    item["record_id"] = str(row["record_id"])
    item["site_id"] = str(row["site_id"])
    item["schema_id"] = str(row["schema_id"])
    item["pool"] = str(row["pool"])
    item["archetype"] = str(row["archetype"])
    item["data"] = payload
    item["content_markdown"] = payload.get("content_markdown")
    return item


def query_tasks(
    data_dir: str | Path,
    *,
    limit: int = 30,
    status: str | None = None,
) -> dict[str, Any]:
    """Read recent task ledger entries ordered by latest update time."""
    limit = max(1, min(int(limit), 500))
    db_path = _find_db(Path(data_dir), "tasks.db")
    if db_path is None:
        return {"tasks": [], "count": 0}
    conn = _connect_readonly(db_path)
    try:
        if not _has_table(conn, "tasks"):
            return {"tasks": [], "count": 0}
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = conn.execute(
            "SELECT task_id, site_id, action, worker_type, status, attempt, max_attempts, "
            f"last_error, created_at, updated_at FROM tasks{where} "
            "ORDER BY updated_at DESC, created_at DESC LIMIT ?;",
            tuple(params),
        ).fetchall()
    finally:
        conn.close()
    tasks = [dict(r) for r in rows]
    return {"tasks": tasks, "count": len(tasks)}


def _update_site_run(site_id: str, **updates: Any) -> None:
    with _SITE_RUNS_LOCK:
        current = _SITE_RUNS.get(site_id)
        if current is not None:
            current.update(updates)


def _site_run_worker(
    site_id: str,
    action: str,
    worker_type: str,
    target_url: str | None,
    params: dict[str, Any],
    sites_dir: Path,
    data_dir: Path,
) -> None:
    """Background single-site collection: safe enqueue + site-isolated worker pool."""
    t0 = time.perf_counter()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(UTC)
        task_id = uuid.uuid4().hex
        task = Task(
            task_id=task_id,
            site_id=site_id,
            worker_type=worker_type,  # type: ignore[arg-type]
            action=action,
            target_url=target_url,
            params=dict(params),
            idempotency_key=f"ui-run:{site_id}:{action}:{task_id}",
            priority=10,
            next_run_at=now,
            created_at=now,
            updated_at=now,
        )
        store = TaskStore(data_dir / "tasks.db")
        try:
            store.enqueue(task, now=now)
        finally:
            store.close()

        had_env = "YGG_ARTIFACT_COMPRESS" in os.environ
        prev_env = os.environ.get("YGG_ARTIFACT_COMPRESS")
        os.environ.setdefault("YGG_ARTIFACT_COMPRESS", "1")
        try:
            pool = run_worker_pool(
                worker_type,
                data_dir,
                sites_dir,
                concurrency=1,
                max_tasks=1000,
                site_id=site_id,
            )
        finally:
            if had_env and prev_env is not None:
                os.environ["YGG_ARTIFACT_COMPRESS"] = prev_env
            else:
                os.environ.pop("YGG_ARTIFACT_COMPRESS", None)

        elapsed = time.perf_counter() - t0
        ok = pool.failed == 0
        message = (
            f"{site_id}/{action} 运行完成：处理 {pool.processed} 条"
            f"（成功 {pool.succeeded}，失败 {pool.failed}），耗时 {elapsed:.1f}s。"
        )
        _update_site_run(
            site_id,
            running=False,
            status="ok" if ok else "failed",
            finished_at=datetime.now(UTC).isoformat(),
            processed=pool.processed,
            succeeded=pool.succeeded,
            failed=pool.failed,
            message=message,
            error=None if ok else message,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced in run state / UI banner
        raw = f"{type(exc).__name__}: {exc}"
        _update_site_run(
            site_id,
            running=False,
            status="failed",
            finished_at=datetime.now(UTC).isoformat(),
            message=f"{site_id}/{action} 运行失败：{raw}",
            error=raw,
        )


def start_site_run(
    site_id: str,
    action: str | None = None,
    limit: int | None = None,
    *,
    sites_dir: str | Path = "sites",
    data_dir: str | Path = ".ygg_data",
) -> dict[str, Any]:
    """Start one real single-site collection in a background thread (non-blocking)."""
    if limit is not None:
        try:
            limit_val = int(limit)
        except (TypeError, ValueError):
            return {"ok": False, "started": False, "message": "limit 必须是 1~200 的整数。"}
        if limit_val < 1 or limit_val > 200:
            return {"ok": False, "started": False, "message": "limit 必须在 1~200 之间。"}
        limit = limit_val
    try:
        manifest = load_manifest(Path(sites_dir), site_id)
    except Exception as exc:  # noqa: BLE001 - invalid site reported to UI
        return {"ok": False, "started": False, "message": f"站点不存在或 manifest 无效：{exc}"}
    resolved_action, resolved_url, params, worker_type = resolve_action_target(
        manifest, action=action
    )
    if limit is not None:
        params["limit"] = limit
    now = datetime.now(UTC)
    with _SITE_RUNS_LOCK:
        current = _SITE_RUNS.get(site_id)
        if current and current.get("running"):
            return {
                "ok": False,
                "started": False,
                "running": True,
                "site_id": site_id,
                "message": f"站点 {site_id} 正在运行中，请勿重复触发。",
            }
        _SITE_RUNS[site_id] = {
            "running": True,
            "status": "running",
            "site_id": site_id,
            "action": resolved_action,
            "worker_type": worker_type,
            "limit": limit,
            "started_at": now.isoformat(),
            "finished_at": None,
            "processed": 0,
            "succeeded": 0,
            "failed": 0,
            "message": f"已开始后台运行 {site_id}（{resolved_action}）…",
            "error": None,
        }
    thread = threading.Thread(
        target=_site_run_worker,
        args=(
            site_id,
            resolved_action,
            worker_type,
            resolved_url,
            dict(params),
            Path(sites_dir),
            Path(data_dir),
        ),
        name=f"ygg-ui-run-{site_id}",
        daemon=True,
    )
    thread.start()
    return {
        "ok": True,
        "started": True,
        "running": True,
        "site_id": site_id,
        "action": resolved_action,
        "worker_type": worker_type,
        "limit": limit,
        "params": dict(params),
        "message": f"已开始后台运行 {site_id}（{resolved_action}），采集完成后自动刷新。",
    }


def get_site_run_states() -> dict[str, dict[str, Any]]:
    """Return a snapshot copy of per-site background run states."""
    with _SITE_RUNS_LOCK:
        return {sid: dict(state) for sid, state in _SITE_RUNS.items()}


def queue_pending_groups(data_dir: str | Path) -> dict[str, Any]:
    """Read-only grouped counts of pending tasks by site/worker/action."""
    db_path = _find_db(Path(data_dir), "tasks.db")
    if db_path is None:
        return {"groups": [], "total": 0}
    conn = _connect_readonly(db_path)
    try:
        if not _has_table(conn, "tasks"):
            return {"groups": [], "total": 0}
        rows = conn.execute(
            "SELECT site_id, worker_type, action, COUNT(*) AS count FROM tasks "
            "WHERE status = 'pending' "
            "GROUP BY site_id, worker_type, action "
            "ORDER BY count DESC, site_id ASC, worker_type ASC, action ASC;"
        ).fetchall()
    finally:
        conn.close()
    groups = [
        {
            "site_id": str(r["site_id"]),
            "worker_type": str(r["worker_type"]),
            "action": str(r["action"]),
            "count": int(r["count"]),
        }
        for r in rows
    ]
    return {"groups": groups, "total": sum(g["count"] for g in groups)}


def purge_pending_tasks(
    data_dir: str | Path,
    *,
    site_id: str | None = None,
    worker_type: str | None = None,
    action: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Preview or delete pending tasks only (``dry_run`` defaults to True).

    In ``dry_run`` mode this uses a pure read-only SQL aggregation and never
    instantiates the write-oriented :class:`TaskStore`, so previewing on an
    empty directory cannot create ``tasks.db`` or run WAL/schema setup.
    """
    db_path = _find_db(Path(data_dir), "tasks.db")
    if db_path is None:
        return {
            "ok": True,
            "dry_run": dry_run,
            "groups": [],
            "total": 0,
            "deleted": 0,
            "message": "任务库不存在，无 pending 任务可清理。",
        }
    if dry_run:
        groups: list[dict[str, Any]] = []
        conn = _connect_readonly(db_path)
        try:
            if _has_table(conn, "tasks"):
                clauses = ["status = 'pending'"]
                params: list[Any] = []
                if worker_type:
                    clauses.append("worker_type = ?")
                    params.append(worker_type)
                if action:
                    clauses.append("action = ?")
                    params.append(action)
                if site_id:
                    clauses.append("site_id = ?")
                    params.append(site_id)
                rows = conn.execute(
                    "SELECT site_id, worker_type, action, status, COUNT(*) AS count "
                    f"FROM tasks WHERE {' AND '.join(clauses)} "
                    "GROUP BY site_id, worker_type, action, status "
                    "ORDER BY count DESC, site_id ASC, worker_type ASC, "
                    "action ASC, status ASC;",
                    tuple(params),
                ).fetchall()
                groups = [
                    {
                        "site_id": str(row["site_id"]),
                        "worker_type": str(row["worker_type"]),
                        "action": str(row["action"]),
                        "status": str(row["status"]),
                        "count": int(row["count"]),
                    }
                    for row in rows
                ]
        finally:
            conn.close()
        total = sum(group["count"] for group in groups)
        return {
            "ok": True,
            "dry_run": True,
            "groups": groups,
            "total": total,
            "deleted": 0,
            "message": f"预演完成：匹配 {total} 条 pending 任务（未删除任何数据）。",
        }

    store = TaskStore(db_path)
    try:
        purge_groups = store.count_purge_groups(
            status="pending",
            worker_type=worker_type or None,
            action=action or None,
            site_id=site_id or None,
        )
        total = sum(group.count for group in purge_groups)
        deleted = store.delete_tasks(
            status="pending",
            worker_type=worker_type or None,
            action=action or None,
            site_id=site_id or None,
        )
        message = f"已清理 {deleted} 条 pending 任务。"
    finally:
        store.close()
    return {
        "ok": True,
        "dry_run": False,
        "groups": [
            {
                "site_id": group.site_id,
                "worker_type": group.worker_type,
                "action": group.action,
                "status": group.status,
                "count": group.count,
            }
            for group in purge_groups
        ],
        "total": total,
        "deleted": deleted,
        "message": message,
    }


def overview(data_dir: str | Path, sites_dir: str | Path) -> dict[str, Any]:
    """Aggregate storage layers, 30 GB budget, site health and recent task stats."""
    data_path = Path(data_dir)
    stats = collect_storage_stats(data_path)
    storage = stats.to_dict()
    layers = storage["layers"]

    task_counts = {s: 0 for s in _TASK_STATUSES}
    site_health: dict[str, dict[str, Any]] = {}
    total_tasks = 0

    tasks_db = _find_db(data_path, "tasks.db")
    if tasks_db is not None:
        conn = _connect_readonly(tasks_db)
        try:
            if _has_table(conn, "tasks"):
                for status_val, cnt in conn.execute(
                    "SELECT status, COUNT(*) FROM tasks GROUP BY status;"
                ).fetchall():
                    key = str(status_val)
                    task_counts[key] = task_counts.get(key, 0) + int(cnt)
                    total_tasks += int(cnt)
                for row in conn.execute(
                    "SELECT site_id, COUNT(*) AS tasks, "
                    "SUM(CASE WHEN status IN ('pending','leased') THEN 1 ELSE 0 END) "
                    "AS active, "
                    "SUM(CASE WHEN status IN ('retry_wait','dead_letter') THEN 1 ELSE 0 END) "
                    "AS failed, "
                    "SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END) AS succeeded, "
                    "MAX(updated_at) AS last_updated_at "
                    "FROM tasks GROUP BY site_id;"
                ).fetchall():
                    site_health[str(row["site_id"])] = {
                        "tasks": int(row["tasks"]),
                        "active": int(row["active"] or 0),
                        "failed": int(row["failed"] or 0),
                        "succeeded": int(row["succeeded"] or 0),
                        "last_status": None,
                        "last_updated_at": (
                            str(row["last_updated_at"])
                            if row["last_updated_at"] is not None
                            else None
                        ),
                    }
                for row in conn.execute(
                    "SELECT site_id, status FROM ("
                    "SELECT site_id, status, ROW_NUMBER() OVER ("
                    "PARTITION BY site_id "
                    "ORDER BY updated_at DESC, created_at DESC, task_id DESC"
                    ") AS rn FROM tasks"
                    ") WHERE rn = 1;"
                ).fetchall():
                    sid = str(row["site_id"])
                    if sid in site_health:
                        site_health[sid]["last_status"] = str(row["status"])
        finally:
            conn.close()

    sites = list_sites(sites_dir, include_test_targets=True)
    empty_health = {
        "tasks": 0,
        "active": 0,
        "failed": 0,
        "succeeded": 0,
        "last_status": None,
        "last_updated_at": None,
    }
    for s in sites:
        s["health"] = site_health.get(s["site_id"], dict(empty_health))

    hot_bytes = int(layers.get("db", {}).get("byte_size", 0))
    lake_bytes = int(layers.get("lake", {}).get("byte_size", 0))
    art_bytes = int(layers.get("artifacts", {}).get("byte_size", 0))
    media_bytes = int(layers.get("media", {}).get("byte_size", 0))
    total_bytes = int(storage["total_bytes"])
    records_tables = layers.get("db", {}).get("tables", {})
    lake_info = storage.get("lake_info") or {}

    return {
        "storage": storage,
        "summary": {
            "hot_bytes": hot_bytes,
            "lake_bytes": lake_bytes,
            "artifacts_bytes": art_bytes,
            "media_bytes": media_bytes,
            "total_bytes": total_bytes,
            "total_text": format_bytes(total_bytes),
            "hot_text": format_bytes(hot_bytes),
            "lake_text": format_bytes(lake_bytes),
            "artifacts_text": format_bytes(art_bytes),
            "media_text": format_bytes(media_bytes),
            "records_rows": int(records_tables.get("records", 0)),
            "artifact_files": int(layers.get("artifacts", {}).get("file_count", 0)),
            "lake_batches": int(lake_info.get("batch_count", 0)),
        },
        "budget": {
            "limit_bytes": BUDGET_BYTES,
            "used_bytes": total_bytes,
            "percent": round(total_bytes / BUDGET_BYTES * 100.0, 2),
            "over_budget": total_bytes > BUDGET_BYTES,
            "limit_text": format_bytes(BUDGET_BYTES),
            "used_text": format_bytes(total_bytes),
        },
        "sites": sites,
        "site_health": site_health,
        "task_counts": task_counts,
        "total_tasks": total_tasks,
        "recent_tasks": query_tasks(data_path, limit=8)["tasks"],
    }


def run_collect_once(data_dir: str | Path, sites_dir: str | Path) -> dict[str, Any]:
    """Dispatch ``schedule run --once`` then run ``watch -c 4`` (re-entrancy guarded)."""
    if not _COLLECT_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "started": False,
            "running": True,
            "message": "全站采集正在执行中，请勿重复触发；本次请求未重复启动。",
        }
    t0 = time.perf_counter()
    try:
        data_path = Path(data_dir)
        data_path.mkdir(parents=True, exist_ok=True)
        store = TaskStore(data_path / "tasks.db")
        try:
            enqueued = scheduler_tick(store, Path(sites_dir))
        finally:
            store.close()

        had_env = "YGG_ARTIFACT_COMPRESS" in os.environ
        prev_env = os.environ.get("YGG_ARTIFACT_COMPRESS")
        os.environ.setdefault("YGG_ARTIFACT_COMPRESS", "1")
        try:
            pool = run_worker_pool(
                "watch",
                data_path,
                Path(sites_dir),
                concurrency=4,
                max_tasks=1000,
            )
        finally:
            if had_env and prev_env is not None:
                os.environ["YGG_ARTIFACT_COMPRESS"] = prev_env
            else:
                os.environ.pop("YGG_ARTIFACT_COMPRESS", None)

        elapsed = time.perf_counter() - t0
        msg = (
            f"全站采集完成：新派单 {len(enqueued)} 条，处理 {pool.processed} 条"
            f"（成功 {pool.succeeded}，失败 {pool.failed}），耗时 {elapsed:.1f}s。"
        )
        return {
            "ok": pool.failed == 0,
            "started": True,
            "running": False,
            "enqueued": len(enqueued),
            "processed": pool.processed,
            "succeeded": pool.succeeded,
            "failed": pool.failed,
            "elapsed_seconds": elapsed,
            "message": msg,
        }
    except Exception as exc:  # noqa: BLE001 - surfaced as action result banner
        return {
            "ok": False,
            "started": True,
            "running": False,
            "message": f"全站采集失败：{type(exc).__name__}: {exc}",
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        _COLLECT_LOCK.release()


def run_gc(data_dir: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Run storage lifecycle GC via ``run_storage_gc`` and return its report."""
    report = run_storage_gc(data_dir, StoragePolicy(), dry_run=dry_run).to_dict()
    verb = "预演完成（未删除任何文件）" if dry_run else "空间回收完成"
    report.update(
        {
            "ok": True,
            "bytes_freed_text": format_bytes(int(report["bytes_freed"])),
            "artifacts_bytes_freed_text": format_bytes(int(report["artifacts_bytes_freed"])),
            "message": (
                f"{verb}：快照清理 {report['files_deleted']} 个，"
                f"任务/事件清理 {report['rows_deleted']} 行，"
                f"预计/共释放 {format_bytes(int(report['bytes_freed']))}。"
            ),
        }
    )
    return report


def run_archive(data_dir: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Run cold-lake Parquet archive via lazy ``run_storage_archive`` (needs ``[lake]``)."""
    try:
        from yggdrasil.storage.archiver import run_storage_archive

        report_obj = run_storage_archive(
            data_dir, StoragePolicy(), dry_run=dry_run
        )
        report = report_obj.to_dict()
    except MaintenanceLockError:
        raise  # surfaced by the HTTP layer as 409 Conflict
    except Exception as exc:  # noqa: BLE001 - includes missing pyarrow [lake] hint
        raw = f"{type(exc).__name__}: {exc}"
        if "pyarrow" in raw.lower() or "[lake]" in raw.lower():
            msg = (
                "冷湖归档依赖 [lake] 可选组（pyarrow / zstandard），当前环境未安装。"
                '请先执行：python -m pip install -e ".[lake]"。原始提示：' + raw
            )
        else:
            msg = f"冷湖归档失败：{raw}"
        return {"ok": False, "dry_run": dry_run, "error": raw, "message": msg}

    verb = "冷湖归档预演完成（未写入/删除数据）" if dry_run else "冷湖归档完成"
    return {
        **report,
        "ok": True,
        "parquet_bytes_text": format_bytes(int(report.get("parquet_bytes_written", 0))),
        "message": (
            f"{verb}：写入批次 {report.get('batches_written', 0)} 个，"
            f"归档 {report.get('rows_archived', 0)} 行，"
            f"清理热库行 {report.get('hot_rows_deleted', 0)} 行，"
            f"实体名片更新 {report.get('entity_files_updated', 0)} 个。"
        ),
    }
