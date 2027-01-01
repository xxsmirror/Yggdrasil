"""TaskStore — SQLite WAL persistent task ledger.

Implements the state machine defined in ``docs/spec.md`` section 2:

* Mandatory WAL pragmas (``journal_mode=WAL``, ``busy_timeout=5000``,
  ``synchronous=NORMAL``, ``foreign_keys=ON``).
* ``enqueue`` idempotency deduplication (active tasks always; succeeded tasks
  only when ``dedupe_succeeded=True``).
* ``claim_next`` executed inside a single ``BEGIN IMMEDIATE`` transaction that
  first reclaims this ``worker_type``'s expired leases, then claims the next
  eligible task ordered by ``priority ASC, next_run_at ASC, created_at ASC``.
* ``renew_lease`` / ``mark_succeeded`` / ``mark_failed`` with strict
  ``lease_owner`` fencing (``LeaseOwnershipError`` on mismatch), exponential
  backoff with a deterministic ``jitter=0.0`` mode, dead-letter isolation, and
  1000-char error truncation.

All time-dependent methods accept an injectable UTC ``now`` so tests run fully
deterministically without ``time.sleep()``.
"""

from __future__ import annotations

import json
import random
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from yggdrasil.contracts.config import (
    default_base_delay_seconds,
    default_lease_ttl_seconds,
    default_max_delay_seconds,
)
from yggdrasil.contracts.errors import LeaseOwnershipError
from yggdrasil.contracts.task import Task

# Statuses considered "active" for idempotency deduplication.
_ACTIVE_STATUSES: tuple[str, ...] = ("pending", "leased", "retry_wait")
_SUCCEEDED_STATUS = "succeeded"
_CLAIM_ORDER = "priority ASC, next_run_at ASC, created_at ASC"


def _to_utc(dt: datetime) -> datetime:
    """Normalize a datetime to aware UTC (naive values are treated as UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso(dt: datetime) -> str:
    """Render a datetime as a canonical ISO-8601 UTC string.

    All stored timestamps share this single format so lexicographic ordering in
    SQLite matches chronological ordering (used by ``ORDER BY`` and the
    ``lease_expires_at < now`` comparison).
    """
    return _to_utc(dt).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _now_or(now: datetime | None) -> datetime:
    return _to_utc(now) if now is not None else datetime.now(UTC)


@dataclass(frozen=True)
class TaskPurgeGroup:
    """One grouped bucket reported by task purge previews."""

    site_id: str
    worker_type: str
    action: str
    status: str
    count: int


class TaskStore:
    """SQLite WAL-backed persistent ledger of :class:`Task` records."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._apply_pragmas()
        self._create_schema()

    # -- connection / schema -------------------------------------------------

    def _apply_pragmas(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA busy_timeout=5000;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.execute("PRAGMA foreign_keys=ON;")
        cur.close()

    def _create_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                task_id          TEXT PRIMARY KEY,
                site_id          TEXT NOT NULL,
                worker_type      TEXT NOT NULL,
                action           TEXT NOT NULL,
                target_url       TEXT,
                params           TEXT NOT NULL,
                idempotency_key  TEXT NOT NULL,
                priority         INTEGER NOT NULL,
                status           TEXT NOT NULL,
                attempt          INTEGER NOT NULL,
                max_attempts     INTEGER NOT NULL,
                lease_owner      TEXT,
                lease_expires_at TEXT,
                next_run_at      TEXT NOT NULL,
                parent_task_id   TEXT,
                last_error       TEXT,
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            );
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_claim "
            "ON tasks(worker_type, status, next_run_at, priority, created_at);"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_idem "
            "ON tasks(idempotency_key, status);"
        )
        cur.close()

    def close(self) -> None:
        self._conn.close()

    # -- row conversion ------------------------------------------------------

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> Task:
        return Task(
            task_id=row["task_id"],
            site_id=row["site_id"],
            worker_type=row["worker_type"],  # type: ignore[arg-type]
            action=row["action"],
            target_url=row["target_url"],
            params=json.loads(row["params"]),
            idempotency_key=row["idempotency_key"],
            priority=row["priority"],
            status=row["status"],  # type: ignore[arg-type]
            attempt=row["attempt"],
            max_attempts=row["max_attempts"],
            lease_owner=row["lease_owner"],
            lease_expires_at=_parse_dt(row["lease_expires_at"]),
            next_run_at=_parse_dt(row["next_run_at"]),  # type: ignore[arg-type]
            parent_task_id=row["parent_task_id"],
            last_error=row["last_error"],
            created_at=_parse_dt(row["created_at"]),  # type: ignore[arg-type]
            updated_at=_parse_dt(row["updated_at"]),  # type: ignore[arg-type]
        )

    # -- enqueue -------------------------------------------------------------

    def enqueue(
        self,
        task: Task,
        dedupe_succeeded: bool = False,
        now: datetime | None = None,
    ) -> tuple[str, bool]:
        """Insert a task unless an active (or, optionally, succeeded) task with
        the same ``idempotency_key`` already exists.

        Returns ``(task_id, inserted)`` — ``inserted`` is ``False`` when the
        request was deduplicated against an existing task.

        Uses ``BEGIN IMMEDIATE`` to atomically check-and-insert, eliminating
        the race window between the SELECT and INSERT under concurrent callers.
        """
        ts = _now_or(now)
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE;")

            # Active-task deduplication (always).
            cur.execute(
                "SELECT task_id FROM tasks "
                "WHERE idempotency_key = ? AND status IN ({}) "
                "ORDER BY created_at DESC LIMIT 1;".format(
                    ",".join("?" for _ in _ACTIVE_STATUSES)
                ),
                (task.idempotency_key, *_ACTIVE_STATUSES),
            )
            row = cur.fetchone()
            if row is not None:
                cur.execute("COMMIT;")
                return row["task_id"], False

            # Succeeded-task deduplication (opt-in).
            if dedupe_succeeded:
                cur.execute(
                    "SELECT task_id FROM tasks "
                    "WHERE idempotency_key = ? AND status = ? "
                    "ORDER BY created_at DESC LIMIT 1;",
                    (task.idempotency_key, _SUCCEEDED_STATUS),
                )
                row = cur.fetchone()
                if row is not None:
                    cur.execute("COMMIT;")
                    return row["task_id"], False

            cur.execute(
                """
                INSERT INTO tasks (
                    task_id, site_id, worker_type, action, target_url, params,
                    idempotency_key, priority, status, attempt, max_attempts,
                    lease_owner, lease_expires_at, next_run_at, parent_task_id,
                    last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.task_id,
                    task.site_id,
                    task.worker_type,
                    task.action,
                    task.target_url,
                    json.dumps(task.params, ensure_ascii=False),
                    task.idempotency_key,
                    task.priority,
                    "pending",
                    task.attempt,
                    task.max_attempts,
                    None,
                    None,
                    _iso(task.next_run_at),
                    task.parent_task_id,
                    task.last_error,
                    _iso(ts),
                    _iso(ts),
                ),
            )
            cur.execute("COMMIT;")
            return task.task_id, True
        except Exception:
            try:
                cur.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            cur.close()

    # -- claim ---------------------------------------------------------------

    def claim_next(
        self,
        worker_type: str,
        lease_owner: str,
        lease_ttl_seconds: int | None = None,
        now: datetime | None = None,
        site_id: str | None = None,
    ) -> Task | None:
        """Atomically reclaim expired leases and claim one eligible task.

        Runs inside a single ``BEGIN IMMEDIATE`` transaction so concurrent
        callers serialize cleanly (no double-claim, no deadlock). When
        ``site_id`` is provided, only tasks for that site are reclaimed/claimed.
        """
        if lease_ttl_seconds is None:
            lease_ttl_seconds = default_lease_ttl_seconds()
        ts = _now_or(now)
        now_iso = _iso(ts)
        cur = self._conn.cursor()
        site_clause = " AND site_id = ?" if site_id is not None else ""
        try:
            cur.execute("BEGIN IMMEDIATE;")

            # Step 1: reclaim expired leases for this worker_type.
            reclaim_params: list[Any] = [worker_type]
            if site_id is not None:
                reclaim_params.append(site_id)
            reclaim_params.append(now_iso)
            cur.execute(
                "SELECT task_id, attempt, max_attempts FROM tasks "
                "WHERE worker_type = ?"
                f"{site_clause} AND status = 'leased' "
                "AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at < ?;",
                reclaim_params,
            )
            for r in cur.fetchall():
                if r["attempt"] >= r["max_attempts"]:
                    cur.execute(
                        "UPDATE tasks SET status = 'dead_letter', "
                        "lease_owner = NULL, lease_expires_at = NULL, "
                        "last_error = 'Lease expired', updated_at = ? "
                        "WHERE task_id = ?;",
                        (now_iso, r["task_id"]),
                    )
                else:
                    cur.execute(
                        "UPDATE tasks SET status = 'pending', "
                        "lease_owner = NULL, lease_expires_at = NULL, "
                        "next_run_at = ?, last_error = 'Lease expired', "
                        "updated_at = ? WHERE task_id = ?;",
                        (now_iso, now_iso, r["task_id"]),
                    )

            # Step 2: claim the next eligible task.
            claim_params: list[Any] = [worker_type]
            if site_id is not None:
                claim_params.append(site_id)
            claim_params.append(now_iso)
            cur.execute(
                "SELECT * FROM tasks "
                "WHERE worker_type = ?"
                f"{site_clause} AND status IN ('pending', 'retry_wait') "
                "AND next_run_at <= ? "
                f"ORDER BY {_CLAIM_ORDER} LIMIT 1;",
                claim_params,
            )
            row = cur.fetchone()
            if row is None:
                cur.execute("COMMIT;")
                return None

            new_expires = _iso(ts + timedelta(seconds=lease_ttl_seconds))
            cur.execute(
                "UPDATE tasks SET status = 'leased', attempt = attempt + 1, "
                "lease_owner = ?, lease_expires_at = ?, updated_at = ? "
                "WHERE task_id = ?;",
                (lease_owner, new_expires, now_iso, row["task_id"]),
            )
            cur.execute("SELECT * FROM tasks WHERE task_id = ?;", (row["task_id"],))
            claimed = cur.fetchone()
            cur.execute("COMMIT;")
            return self._row_to_task(claimed) if claimed is not None else None
        except Exception:
            try:
                cur.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            cur.close()

    # -- lease / terminal transitions ---------------------------------------

    def renew_lease(
        self,
        task_id: str,
        lease_owner: str,
        extend_seconds: int,
        now: datetime | None = None,
    ) -> None:
        """Extend the lease for a task owned by ``lease_owner``.

        Uses an atomic conditional UPDATE (``WHERE status='leased' AND
        lease_owner=?``) so a stale worker can never overwrite a newer lease.
        Raises :class:`LeaseOwnershipError` when the lease is not owned by the
        caller.
        """
        ts = _now_or(now)
        now_iso = _iso(ts)
        new_expires = _iso(ts + timedelta(seconds=extend_seconds))
        cur = self._conn.cursor()
        try:
            cur.execute(
                "UPDATE tasks SET lease_expires_at = ?, updated_at = ? "
                "WHERE task_id = ? AND status = 'leased' AND lease_owner = ?;",
                (new_expires, now_iso, task_id, lease_owner),
            )
            if cur.rowcount != 1:
                raise LeaseOwnershipError(
                    f"Lease for task {task_id!r} is not owned by {lease_owner!r}"
                )
        finally:
            cur.close()

    def mark_succeeded(
        self,
        task_id: str,
        lease_owner: str,
        now: datetime | None = None,
    ) -> None:
        """Mark a task as succeeded, fencing on lease ownership.

        Uses an atomic conditional UPDATE so a stale worker can never
        overwrite a newer lease. Raises :class:`LeaseOwnershipError` on
        mismatch.
        """
        ts = _now_or(now)
        now_iso = _iso(ts)
        cur = self._conn.cursor()
        try:
            cur.execute(
                "UPDATE tasks SET status = 'succeeded', lease_owner = NULL, "
                "lease_expires_at = NULL, updated_at = ? "
                "WHERE task_id = ? AND status = 'leased' AND lease_owner = ?;",
                (now_iso, task_id, lease_owner),
            )
            if cur.rowcount != 1:
                raise LeaseOwnershipError(
                    f"Lease for task {task_id!r} is not owned by {lease_owner!r}"
                )
        finally:
            cur.close()

    def mark_failed(
        self,
        task_id: str,
        lease_owner: str,
        error_msg: str,
        retryable: bool = True,
        base_delay: int | None = None,
        max_delay: int | None = None,
        jitter: float = 0.0,
        now: datetime | None = None,
    ) -> None:
        """Record a failure, transitioning to retry_wait or dead_letter.

        Uses an atomic conditional UPDATE so a stale worker can never
        overwrite a newer lease. Raises :class:`LeaseOwnershipError` on
        mismatch.
        """
        if base_delay is None:
            base_delay = default_base_delay_seconds()
        if max_delay is None:
            max_delay = default_max_delay_seconds()
        ts = _now_or(now)
        now_iso = _iso(ts)
        truncated = (error_msg or "")[:1000]
        cur = self._conn.cursor()
        try:
            # Read attempt/max_attempts first (needed for backoff calculation).
            cur.execute(
                "SELECT attempt, max_attempts FROM tasks "
                "WHERE task_id = ? AND status = 'leased' AND lease_owner = ?;",
                (task_id, lease_owner),
            )
            row = cur.fetchone()
            if row is None:
                raise LeaseOwnershipError(
                    f"Lease for task {task_id!r} is not owned by {lease_owner!r}"
                )
            attempt = row["attempt"]
            can_retry = retryable and attempt < row["max_attempts"]
            if can_retry:
                delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
                if jitter > 0:
                    delay += random.uniform(0, jitter)
                next_run = _iso(ts + timedelta(seconds=delay))
                cur.execute(
                    "UPDATE tasks SET status = 'retry_wait', next_run_at = ?, "
                    "lease_owner = NULL, lease_expires_at = NULL, "
                    "last_error = ?, updated_at = ? "
                    "WHERE task_id = ? AND status = 'leased' AND lease_owner = ?;",
                    (next_run, truncated, now_iso, task_id, lease_owner),
                )
                if cur.rowcount != 1:
                    raise LeaseOwnershipError(
                        f"Lease for task {task_id!r} is not owned by {lease_owner!r}"
                    )
            else:
                cur.execute(
                    "UPDATE tasks SET status = 'dead_letter', lease_owner = NULL, "
                    "lease_expires_at = NULL, last_error = ?, "
                    "updated_at = ? "
                    "WHERE task_id = ? AND status = 'leased' AND lease_owner = ?;",
                    (truncated, now_iso, task_id, lease_owner),
                )
                if cur.rowcount != 1:
                    raise LeaseOwnershipError(
                        f"Lease for task {task_id!r} is not owned by {lease_owner!r}"
                    )
        finally:
            cur.close()

    # -- read helpers --------------------------------------------------------

    def get_task(self, task_id: str) -> Task | None:
        cur = self._conn.cursor()
        try:
            cur.execute("SELECT * FROM tasks WHERE task_id = ?;", (task_id,))
            row = cur.fetchone()
            return self._row_to_task(row) if row is not None else None
        finally:
            cur.close()

    def list_tasks(
        self,
        worker_type: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Task]:
        query = "SELECT * FROM tasks"
        clauses: list[str] = []
        params: list[Any] = []
        if worker_type is not None:
            clauses.append("worker_type = ?")
            params.append(worker_type)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at ASC LIMIT ? OFFSET ?;"
        params.extend([limit, offset])
        cur = self._conn.cursor()
        try:
            cur.execute(query, params)
            return [self._row_to_task(r) for r in cur.fetchall()]
        finally:
            cur.close()

    def count_by_status(self, status: str) -> int:
        cur = self._conn.cursor()
        try:
            cur.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE status = ?;", (status,)
            )
            return int(cur.fetchone()["c"])
        finally:
            cur.close()

    def count_all(self) -> int:
        cur = self._conn.cursor()
        try:
            cur.execute("SELECT COUNT(*) AS c FROM tasks;")
            return int(cur.fetchone()["c"])
        finally:
            cur.close()

    # -- controlled purge ----------------------------------------------------

    @staticmethod
    def _purge_filter(
        *,
        status: str | None = None,
        worker_type: str | None = None,
        action: str | None = None,
        site_id: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if worker_type is not None:
            clauses.append("worker_type = ?")
            params.append(worker_type)
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if site_id is not None:
            clauses.append("site_id = ?")
            params.append(site_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, params

    def count_purge_groups(
        self,
        *,
        status: str | None = None,
        worker_type: str | None = None,
        action: str | None = None,
        site_id: str | None = None,
    ) -> list[TaskPurgeGroup]:
        """Group matching tasks by ``(site_id, worker_type, action, status)``."""
        where, params = self._purge_filter(
            status=status, worker_type=worker_type, action=action, site_id=site_id
        )
        query = (
            "SELECT site_id, worker_type, action, status, COUNT(*) AS count "
            f"FROM tasks{where} "
            "GROUP BY site_id, worker_type, action, status "
            "ORDER BY count DESC, site_id ASC, worker_type ASC, action ASC, status ASC;"
        )
        cur = self._conn.cursor()
        try:
            cur.execute(query, params)
            return [
                TaskPurgeGroup(
                    site_id=row["site_id"],
                    worker_type=row["worker_type"],
                    action=row["action"],
                    status=row["status"],
                    count=int(row["count"]),
                )
                for row in cur.fetchall()
            ]
        finally:
            cur.close()

    def delete_tasks(
        self,
        *,
        status: str | None = None,
        worker_type: str | None = None,
        action: str | None = None,
        site_id: str | None = None,
        allow_unfiltered: bool = False,
    ) -> int:
        """Delete matching tasks atomically and return the actual deleted count.

        Hard safety guard: an unfiltered delete (all four filters empty) is
        refused unless the caller explicitly opts in with
        ``allow_unfiltered=True``.
        """
        has_filter = any(value for value in (status, worker_type, action, site_id))
        if not has_filter and not allow_unfiltered:
            raise ValueError(
                "refusing unfiltered delete of all tasks: provide at least one "
                "filter (status/worker_type/action/site_id) or explicitly pass "
                "allow_unfiltered=True"
            )
        where, params = self._purge_filter(
            status=status, worker_type=worker_type, action=action, site_id=site_id
        )
        cur = self._conn.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE;")
            cur.execute(f"DELETE FROM tasks{where};", params)
            deleted = max(0, int(cur.rowcount))
            cur.execute("COMMIT;")
            return deleted
        except Exception:
            try:
                cur.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            cur.close()




