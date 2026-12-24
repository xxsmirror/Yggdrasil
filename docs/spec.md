# Yggdrasil — Core Technical Specification (v1.0)

## 1. Core Contracts (`src/yggdrasil/contracts/`)

### 1.1 `Task` (`task.py`)
The sole scheduling primitive driving all workers.
- `task_id: str` — Globally unique identifier (UUID4 hex or ULID).
- `site_id: str` — Target plugin folder name under `sites/`.
- `worker_type: Literal["watch", "graph", "media"]` — Target worker pool.
- `action: str` — Site-defined action name (e.g., `poll`, `fetch_page`, `download`).
- `target_url: str | None = None` — Target URL if applicable.
- `params: dict[str, Any] = {}` — Lightweight parameters (pagination cursors, IDs). Never embed raw HTML or binary payloads.
- `idempotency_key: str` — Deduplication key preventing duplicate active tasks.
- `priority: int = 50` — Integer `0..100`, smaller means higher priority (recommended: Watch=10, Graph=50, Media=80).
- `status: Literal["pending", "leased", "succeeded", "retry_wait", "dead_letter", "cancelled"] = "pending"`.
- `attempt: int = 0` — Execution count incremented atomically upon lease claim.
- `max_attempts: int = 3` — Maximum allowed attempts (>= 1).
- `lease_owner: str | None = None` — Worker instance identifier (e.g., `graph-pid1234`).
- `lease_expires_at: datetime | None = None` — UTC lease deadline.
- `next_run_at: datetime` — Earliest UTC timestamp when the task is eligible for claim.
- `parent_task_id: str | None = None` — Upstream task ID for lineage tracking.
- `last_error: str | None = None` — Truncated error summary (max 1000 chars).
- `created_at: datetime`, `updated_at: datetime` — UTC timestamps.

### 1.2 `Event` (`event.py`)
Read-only audit, telemetry, and alerting record. NEVER triggers workers.
- `event_id: str`
- `event_type: Literal["task_created", "task_succeeded", "task_failed", "task_dead_letter", "diff_detected", "artifact_saved", "circuit_open", "custom"]`
- `severity: Literal["info", "warning", "error", "critical"] = "info"`
- `site_id: str`
- `task_id: str | None = None`
- `message: str`
- `metadata: dict[str, Any] = {}`
- `created_at: datetime` (UTC)

### 1.3 `Artifact` (`artifact.py`)
Metadata pointer to raw acquired material stored on disk (HTML, JSON, PDF, video, etc.).
- `artifact_id: str`
- `site_id: str`
- `task_id: str`
- `source_url: str | None = None`
- `content_type: str` (e.g., `text/html`, `application/json`, `application/pdf`)
- `http_status: int | None = None`
- `etag: str | None = None`
- `content_hash: str` (SHA-256 hex digest of raw bytes)
- `byte_size: int`
- `storage_uri: str` — Relative path under ArtifactStore root (NEVER an absolute local path).
- `fetched_at: datetime` (UTC)

### 1.4 `Record` (`record.py`)
Versioned, structured business data extracted from an Artifact.
- `record_id: str`
- `site_id: str`
- `task_id: str`
- `artifact_id: str | None = None`
- `schema_id: str` (e.g., `docs.article`)
- `schema_version: str` (semver string, e.g., `"1.0"`)
- `entity_key: str` (site-scoped business key for upsert/deduplication)
- `content_hash: str` (SHA-256 of canonicalized JSON `data` for diff detection)
- `data: dict[str, Any]`
- `extracted_at: datetime` (UTC)

### 1.5 Plugin Interfaces & Capability Gating (`plugin.py`, `capabilities.py`)
- `SiteManifest`: Pydantic model validating `sites/<site_id>/manifest.yaml`.
  - Required fields: `site_id`, `name`, `version`, `mode` (`lite` | `full`), `workers` (non-empty list of worker types), `capabilities` (list of declared capability names), `external_bins` (list[str]), `rate_limit` (`requests_per_minute`, `max_concurrency`), `default_sinks`, `export` (`entry_worker`, `entry_action`, `default_sink`, `extra_assets`).
  - Optional field: `schedules: list[ScheduleSpec] = []` (backward compatible — existing manifests without it load unchanged).
- `ScheduleSpec`: one periodic dispatch rule.
  - `action: str`, `worker: Literal["watch","graph","media"]`, `interval_seconds: int` (>= 10), `target_url: str | None = None`, `params: dict[str, Any] = {}`, `priority: int = 50` (0..100), `enabled: bool = True`.
- `PluginResult`: Pure return envelope from plugins:
  - `artifacts: list[Artifact] = []`
  - `records: list[Record] = []`
  - `next_tasks: list[TaskSpec] = []` (lightweight task creation specs converted into full `Task` by the worker)
  - `events: list[EventSpec] = []`
- `CapabilityContext` (Protocol + Gated wrapper):
  - Exposes declared capabilities (`http`, `browser`, `proxy`, `rate_limit`, `retry`, `auth`, `artifact_writer`).
  - Accessing any capability NOT listed in `manifest.yaml` MUST raise `CapabilityNotDeclaredError` at runtime.

## 2. `TaskStore` State Machine (SQLite WAL)

### 2.1 SQLite Connection Pragmas (Mandatory)
- `PRAGMA journal_mode=WAL;`
- `PRAGMA busy_timeout=5000;`
- `PRAGMA synchronous=NORMAL;`
- `PRAGMA foreign_keys=ON;`

### 2.2 Legal Transitions
- `enqueue(...)`:
  - If an active task (`pending`, `leased`, `retry_wait`) already exists with the same `idempotency_key`, do NOT insert; return `(existing_task_id, False)`.
  - If `dedupe_succeeded=True` and a `succeeded` task exists with the same `idempotency_key`, do NOT insert; return `(existing_task_id, False)`.
  - Otherwise insert with `status='pending'` and return `(new_task_id, True)`.
- `claim_next(worker_type, lease_owner, lease_ttl_seconds=60, now=None)`:
  - Executed inside a single `BEGIN IMMEDIATE` transaction.
  - Step 1 (Reclaim expired leases for `worker_type`): Find tasks where `status='leased'` AND `lease_expires_at < now`.
    - If `attempt >= max_attempts`: transition to `dead_letter`, clear lease fields, set `last_error="Lease expired"`.
    - Else: transition to `pending` (immediately eligible) or `retry_wait`, clear lease fields, set `last_error="Lease expired"`.
  - Step 2 (Claim): Select 1 task where `worker_type = ?` AND `status IN ('pending', 'retry_wait')` AND `next_run_at <= now`, ordered by `priority ASC, next_run_at ASC, created_at ASC`.
  - Update selected row: `status='leased'`, `attempt = attempt + 1`, `lease_owner = ?`, `lease_expires_at = now + lease_ttl_seconds`, `updated_at = now`.
- `renew_lease(task_id, lease_owner, extend_seconds, now=None)`:
  - Atomic conditional UPDATE: `UPDATE tasks SET lease_expires_at = ? WHERE task_id = ? AND status = 'leased' AND lease_owner = ?`.
  - If `cursor.rowcount != 1`: raise `LeaseOwnershipError`.
  - This eliminates the check-then-act race; a stale worker can never overwrite a newer lease.
- `mark_succeeded(task_id, lease_owner, now=None)`:
  - Atomic conditional UPDATE: `UPDATE tasks SET status = 'succeeded', lease_owner = NULL, lease_expires_at = NULL WHERE task_id = ? AND status = 'leased' AND lease_owner = ?`.
  - If `cursor.rowcount != 1`: raise `LeaseOwnershipError`.
- `mark_failed(task_id, lease_owner, error_msg, retryable=True, base_delay=30, max_delay=3600, jitter=0.0, now=None)`:
  - Read `attempt` and `max_attempts` with the same atomic conditional guard.
  - Truncate `error_msg` to 1000 chars.
  - If `retryable` AND `attempt < max_attempts`:
    - `delay = min(base_delay * (2 ** (attempt - 1)), max_delay)` (plus optional jitter when `jitter > 0`).
    - Atomic conditional UPDATE: `SET status='retry_wait', next_run_at = ?, lease_owner = NULL, lease_expires_at = NULL WHERE task_id = ? AND status = 'leased' AND lease_owner = ?`.
    - If `cursor.rowcount != 1`: raise `LeaseOwnershipError`.
  - Else:
    - Atomic conditional UPDATE: `SET status='dead_letter', lease_owner = NULL, lease_expires_at = NULL WHERE task_id = ? AND status = 'leased' AND lease_owner = ?`.
    - If `cursor.rowcount != 1`: raise `LeaseOwnershipError`.

### 2.3 Execution Semantics — At-least-once (至少一次)

The Yggdrasil execution model guarantees **at-least-once** semantics:

- **Task execution**: A task is guaranteed to be executed **at least once**.
  Due to lease expiration, network partitions, or worker crashes, a task
  may be executed **more than once** (e.g., a worker claims a task, crashes
  before `mark_succeeded`, the lease expires, and another worker re-claims
  and re-executes it). This is by design — the system prioritizes *not losing
  work* over *not duplicating work*.

- **Idempotency**: Callers MUST supply a deterministic `idempotency_key` so
  that duplicate executions are deduplicated at the storage layer. When
  `dedupe_succeeded=True`, a previously-succeeded task with the same key is
  not re-enqueued. When `dedupe_succeeded=False` (default), only active
  tasks (`pending`/`leased`/`retry_wait`) are deduplicated; a new task
  with the same key may be inserted after a prior task has succeeded.

- **RecordStore idempotency**: `RecordStore.save()` uses `ON CONFLICT(record_id)
  DO UPDATE`, so re-saving the same `record_id` is idempotent — the latest
  content overwrites the prior version. This is safe under at-least-once
  execution because the `content_hash` field enables callers to detect
  actual changes (e.g., the Watch worker's diff logic).

- **TaskStore atomicity**: All state transitions (`enqueue`, `claim_next`,
  `renew_lease`, `mark_succeeded`, `mark_failed`) use `BEGIN IMMEDIATE`
  transactions or atomic conditional UPDATEs to eliminate race conditions
  under concurrent multi-process access.

## 2.4 Scheduler — 极简无状态定时发条 (`runtime/scheduler.py`)

- No new DB table. Scans `sites_dir` for valid manifests, reads each `schedules` list
  (only `enabled=True` rules), and dispatches via the existing `TaskStore.enqueue`.
- Idempotent time bucket: `bucket = int(now.timestamp()) // schedule.interval_seconds`;
  idempotency key `sched:{site_id}:{action}:{bucket}`. The same period never dispatches
  twice (even across scheduler restarts); crossing into a new bucket enqueues a fresh round.
- `tick(now=...) -> list[str]` dispatches one round; `run_loop(max_ticks=..., poll_interval=...,
  clock=..., sleeper=...)` loops (all time/sleep injectable → zero real `time.sleep()` in tests).
- CLI: `ygg schedule run [--once | --max-ticks N] [--poll-interval 5]`. Pair with
  `ygg run --worker <watch|graph|media>`; scheduler and worker coordinate purely via the ledger.

## 3. Hand-Calculated Acceptance Baselines (Deterministic)

### Baseline A — Idempotency & Priority Ordering
- Enqueue 4 tasks at `T=0`:
  1. `T1`: `graph`, `priority=50`, `idempotency_key="k1"` -> inserted (`True`)
  2. `T2`: `graph`, `priority=50`, `idempotency_key="k1"` -> deduplicated (`False`, returns `T1.task_id`)
  3. `T3`: `watch`, `priority=10`, `idempotency_key="k2"` -> inserted (`True`)
  4. `T4`: `graph`, `priority=20`, `idempotency_key="k3"` -> inserted (`True`)
- Total rows in `tasks` table = `3`.
- `claim_next("graph", "w1", now=T0)` returns `T4` first, next call returns `T1`, third call returns `None`.
- `claim_next("watch", "w2", now=T0)` returns `T3`, next call returns `None`.

### Baseline B — Exponential Backoff & Dead-Letter Isolation
- Config: `base_delay=30`, `max_delay=3600`, `max_attempts=3`, `jitter=0.0`, reference time `T=0`.
- Claim 1 at `T=0` (`attempt=1`), `mark_failed(retryable=True, now=T0)` -> `status='retry_wait'`, `next_run_at = T+30s`.
- `claim_next(..., now=T+29s)` -> `None`.
- `claim_next(..., now=T+30s)` -> returns task (`attempt=2`).
- `mark_failed(retryable=True, now=T+30s)` -> delay = `30 * 2^(2-1) = 60s` -> `status='retry_wait'`, `next_run_at = T+90s`.
- `claim_next(..., now=T+89s)` -> `None`.
- `claim_next(..., now=T+90s)` -> returns task (`attempt=3`).
- `mark_failed(retryable=True, now=T+90s)` -> `attempt == max_attempts` -> `status='dead_letter'`.
- `claim_next(..., now=T+10000s)` -> `None`.

### Baseline C — Lease Expiration Recovery & Fencing
- Config: `lease_ttl=60`, `max_attempts=2`, reference time `T=0`.
- Worker A claims at `T=0` -> `attempt=1`, `lease_owner="worker-A"`, `lease_expires_at=T+60s`.
- Worker B calls `claim_next(..., now=T+59s)` -> `None`.
- Worker B calls `claim_next(..., now=T+61s)` -> expired lease reclaimed, task re-leased to Worker B (`attempt=2`, `lease_owner="worker-B"`, `lease_expires_at=T+121s`).
- Stale Worker A attempts `mark_succeeded(task_id, "worker-A", now=T+62s)` -> raises `LeaseOwnershipError`.
- Worker B calls `mark_succeeded(task_id, "worker-B", now=T+62s)` -> succeeds, `status='succeeded'`.

### Baseline D — Runtime & Static Architecture Fences
- Runtime fence: A plugin whose `manifest.yaml` declares `capabilities: ["http"]` calls `ctx.browser` -> raises `CapabilityNotDeclaredError`.
- Static AST fence: Any `.py` under `sites/` (outside `tests/`) importing `httpx` or `sqlite3`, OR `workers/watch` importing `workers/graph` -> fails `tests/architecture/test_import_boundaries.py`.