# Yggdrasil — Session Handoff

## Current Status
- Active Stage: **Stage 2 — Skeleton Initialization, Architecture Linter & First Commit**
- Completed: Stage 1 (Core spec, modular rules, hand-calculated baselines finalized).
- Slice 0 (Stage 2): **DONE — pending user confirmation for first atomic Git commit.**
- Slice 1 (storage layer): **DONE — pending user confirmation for Git commit.**
- Slice 2 (capabilities + plugin_loader): **DONE — pending user confirmation for Git commit.**
- Slice 3 (runtime workers + CLI + validation targets): **DONE — pending user confirmation for Git commit.**

## Slice 3 Completion Record
- `src/yggdrasil/runtime/workers/_dispatch.py` — shared *pure* helpers only (no worker classes,
  no cross-worker imports, no `BaseCrawler` god-class per 20-coding-standards.md):
  - `execute_plugin(mode, ...)` — dispatches `lite` (`parser.parse(artifact, raw_bytes)`) vs
    `full` (`connector.run(task, ctx)`); raises `ContractViolationError` on bad mode/missing module.
  - `persist_plugin_result(...)` — writes records (via injectable `record_writer`), converts
    `next_tasks` into full `Task` with `parent_task_id` set + `dedupe_succeeded=True` (graph
    traversal dedup + loop prevention), appends events.
  - `classify_error` / `mark_failed_safe` — classifies retryable (network/429/5xx/transient) vs
    non-retryable (404, undeclared capability, contract violation) and records via `TaskStore.mark_failed`.
- `src/yggdrasil/runtime/workers/graph/graph.py` — `GraphWorker`: claims only `worker_type="graph"`.
  `lite` fetches via gated `ctx.http`, persists via `ArtifactStore`, calls `parser.parse`;
  `full` calls `connector.run`. `run_once(now=...)` + `run_until_empty(max_tasks, now=...)`.
- `src/yggdrasil/runtime/workers/watch/watch.py` — `WatchWorker`: claims only `worker_type="watch"`,
  lite/full dual mode. Core **diff**: consults `RecordStore.latest(site_id, entity_key)` and only
  writes a record + appends `event_type="diff_detected"` on first sight or `content_hash` change;
  unchanged entities are skipped silently. On a *real change* it derives a `worker_type="graph"`
  task (cross-workshop dispatch purely via the `TaskStore` ledger — watch never imports graph).
  `run_once` / `run_until_empty`.
- Worker isolation: `watch` and `graph` live in separate subpackages and import **zero** from each
  other; both import only `runtime.workers._dispatch` (not a worker subpackage) — verified by
  `tests/architecture/` AST audit.
- `src/yggdrasil/runtime/cli.py` — unified `ygg` control plane: `--data-dir` (env `YGG_DATA_DIR`,
  fallback `./.ygg_data`) + `--sites-dir` (default `./sites`); `site list`, `enqueue`,
  `run --worker <watch|graph> [--once|--max-tasks N]`, `status` (per-status counts, total records,
  last 5 read-only events).
- Target A `sites/target_static_html/` (`lite`, `workers:[graph]`, caps `[http, rate_limit, retry]`):
  3 interlinked static-HTML pages; parser extracts content + outgoing links → graph traversal that
  crawls each page once and dedupes back-links (no infinite loop).
- Target B `sites/target_paginated_api/` (`full`, `workers:[watch]`, caps `[http, rate_limit, retry]`,
  manifest+connector+parser+schema): `next_cursor`-paginated JSON ranking API; watch diffing yields
  round1 = all-new diffs, round2 = 0 diffs, round3 = exactly 1 diff + 1 derived graph task.
- Both targets use only stdlib + `yggdrasil.contracts` (no `httpx`/`sqlite3`/etc.) — AST-audited.
- Tests: `tests/runtime/` (dispatch, graph worker incl. non-graph skip, watch worker 3-round diff,
  CLI end-to-end via Typer `CliRunner`) + `tests/integration/test_slice3_targets.py` (drives the
  shipped targets end-to-end). All offline (`httpx.MockTransport` + `tmp_path` + explicit UTC
  `now`; zero real network, zero `time.sleep()`).
- Verification (Conda env `Yggdrasil`): `ruff check src tests` → **All checks passed**;
  `ygg --help` → prints `enqueue`/`run`/`status`/`site`; `pytest -q` → **115 passed in ~3.3s**
  (includes `tests/architecture/` AST boundary linter + `tests/contracts/` + storage + caps).
- Scope respected: no Playwright/browser capability, no `workers/media`, no `exporter/`;
  `contracts/` and `storage/` untouched; `capabilities/` untouched.


## Slice 2 Completion Record
- `src/yggdrasil/capabilities/proxy.py` — proxy read ONLY from `YGG_HTTP_PROXY`/`YGG_HTTPS_PROXY`
  env vars or explicit config (never hardcoded); `sanitize_headers()` redacts
  `Authorization`/`Cookie`/`Set-Cookie`/`Proxy-Authorization`/`x-api-key`/etc.
  before any headers hit disk (40-security.md).
- `src/yggdrasil/capabilities/rate_limit.py` — site-isolated token-bucket
  (`requests_per_minute`) + counting-semaphore concurrency (`max_concurrency`).
  Injectable `clock` + `sleeper`; tests run with zero real `time.sleep()`.
- `src/yggdrasil/capabilities/retry.py` — exponential backoff (`base*2**(n-1)`,
  capped, deterministic `jitter=0.0`), retryable (429/5xx, transport) vs
  non-retryable (404) classification; `CircuitBreaker` trips after N consecutive
  403/429/401 (auth) → `open` (fast-fail) → cooldown → single `half-open` probe
  → close/reopen.
- `src/yggdrasil/capabilities/http.py` — `httpx` wrapped lazily (loads without the
  `[http]` group; never imports playwright/browser/storage). Chains proxy +
  rate_limit + retry + breaker; accepts an injectable `httpx.BaseTransport`
  (tests mount `httpx.MockTransport`, fully offline). Returns normalized
  `HTTPResponse` (`url`, `status_code`, sanitized `headers`, `content`, `etag`,
  `content_type`).
- `src/yggdrasil/capabilities/auth.py` — `CredentialProvider` reads ONLY from
  env vars or an injected mapping / file path; no secrets written to source.
- `src/yggdrasil/runtime/plugin_loader.py` — loads `manifest.yaml` → `SiteManifest`
  by `site_id` from a given `sites_dir`; dynamically loads `parser.py` (always)
  and `connector.py` (`mode: full`) via `importlib` (NO static `sites.*` import).
  `build_capability_context` wires real capability instances + an injected
  `artifact_writer` callback (dependency inversion) into a gated context;
  undeclared capabilities still raise `CapabilityNotDeclaredError`.
- `contracts/capabilities.py` — **minor additive extension**: `GatedCapabilityContext`
  now accepts an optional `providers` map (name → factory) so the runtime can inject
  real instances while still gating undeclared access. Fully backward-compatible;
  existing placeholder behaviour and all prior tests unchanged. (Reported per
  instruction; no other contracts touched.)
- `tests/capabilities/` (proxy, rate_limit, retry, http, auth) + `tests/runtime/test_plugin_loader.py`
  — all offline & deterministic (`tmp_path` + `httpx.MockTransport` + injected
  clock/sleeper; zero real network, zero real `time.sleep()`). Covers proxy config
  + header redaction, exact token-bucket cadence, backoff & 403/429 breaker trips,
  full HTTP chain, credential injection, legal lite/full loading, missing-file
  errors, and capability gating allow/deny.
- Verification (Conda env `Yggdrasil`): `pip install -e ".[http,dev]"` OK;
  `ruff check src tests` → **All checks passed**; `pytest -q` → **100 passed in ~1.8s**
  (includes `tests/architecture/` AST boundary linter + `tests/contracts/`).
- Scope respected: no workers/watch|graph|media, no full CLI commands, no Playwright
  browser capability, no exporter/. storage/ and sites/_template/ untouched except
  reading; contracts/ extended only additively as reported above.

## Slice 1 Completion Record
- `src/yggdrasil/storage/task_store.py` — `TaskStore` (SQLite WAL):
  - 4 mandatory PRAGMAs (`journal_mode=WAL`, `busy_timeout=5000`, `synchronous=NORMAL`, `foreign_keys=ON`).
  - `enqueue` idempotency: active tasks (`pending`/`leased`/`retry_wait`) always deduplicated; `succeeded` tasks deduplicated only when `dedupe_succeeded=True`.
  - `claim_next` runs inside a single `BEGIN IMMEDIATE` transaction: first reclaims this `worker_type`'s expired leases (dead-letter when `attempt >= max_attempts`, else back to `pending`), then claims one task ordered by `priority ASC, next_run_at ASC, created_at ASC`.
  - `renew_lease` / `mark_succeeded` / `mark_failed` strictly fence on `lease_owner` (raise `LeaseOwnershipError` on mismatch). `mark_failed` uses exponential backoff `min(base_delay * 2**(attempt-1), max_delay)` with deterministic `jitter=0.0` mode, dead-letter isolation, and 1000-char error truncation.
  - `get_task`, `list_tasks`, `count_by_status`, `count_all` read helpers. All time methods accept injectable UTC `now`.
- `src/yggdrasil/storage/artifact_store.py` — `ArtifactStore`: writes raw bytes under
  `<site_id>/<YYYY-MM-DD>/<sha256[:2]>/<artifact_id>.<ext>`, computes SHA-256 + byte_size,
  returns `Artifact` with a relative POSIX `storage_uri` (no drive letter / absolute path);
  `read_bytes` guards against `..` traversal and absolute-path escapes.
- `src/yggdrasil/storage/record_store.py` — `RecordStore` (save + `latest(site_id, entity_key)`
  + `list_by_site`) and `EventStore` (append-only `append` + filtered `query`, no scheduling logic).
- `src/yggdrasil/storage/sinks/` — `Sink` Protocol + pure-stdlib `JsonlSink` and `MarkdownSink`
  (`ExcelSink` deferred to Slice 5; no `openpyxl` introduced).
- `tests/storage/` — offline deterministic tests (all `tmp_path`, zero `time.sleep()`):
  - `test_baseline_a_idempotency_and_priority`, `test_baseline_b_exponential_backoff_and_dead_letter`,
    `test_baseline_c_lease_expiration_and_fencing` (hand-calculated baselines).
  - Concurrency test: 4 worker threads each holding an independent SQLite connection claim the
    same 12-task batch — every task claimed exactly once, no lock errors.
  - `ArtifactStore` (relative path + traversal safety), `RecordStore`, `EventStore`,
    `JsonlSink`/`MarkdownSink` unit tests.
- Verification (Conda env `Yggdrasil`): `ruff check src/yggdrasil/storage tests/storage` →
  **All checks passed**; `pytest -q` → **45 passed in ~1.4s** (includes `tests/architecture/`
  AST boundary linter, which confirms the new storage modules are import-boundary clean).
- Scope respected: contracts/ interfaces untouched; no capabilities/runtime/exporter/sites edits.

## Slice 0 Completion Record
- `pyproject.toml`: src-layout, package `yggdrasil`, CLI `ygg`, Python >= 3.11.
  Core deps: `pydantic`, `pyyaml`, `typer`. Optional groups: `http` (httpx, curl-cffi),
  `browser` (playwright), `excel` (openpyxl), `dev` (pytest, ruff).
- `src/yggdrasil/` skeleton: `contracts/`, `capabilities/`, `storage/`, `runtime/`, `exporter/`.
- `contracts/` fully implemented: `errors.py`, `task.py`, `event.py`, `artifact.py`,
  `record.py`, `plugin.py` (SiteManifest/PluginResult/TaskSpec/EventSpec), `capabilities.py`
  (CapabilityContext Protocol + `GatedCapabilityContext` raising `CapabilityNotDeclaredError`).
- Minimal CLI placeholder: `ygg --help` runs cleanly.
- `sites/_template/` sample: `manifest.yaml` + minimal `parser.py`.
- `tests/architecture/_linter.py` + `test_import_boundaries.py`: pure-stdlib AST import-boundary
  linter enforcing `docs/rules/10-architecture.md` (all 6 layers + worker isolation + sites
  forbidden deps). Includes Baseline D negative tests (temporary violating code intercepted).
- `tests/contracts/test_capability_gating.py`: manifest validation + Baseline D runtime fence.
- Verification (Conda env `Yggdrasil`): `pip install -e ".[dev]"` OK, `ygg --help` OK,
  `pytest -q` → **21 passed in 0.62s**.
- Scope respected: NO SQLite TaskStore, HTTP client, Playwright, or Exporter logic written.

## Planned Slice Roadmap
- **Slice 1**: `storage/` layer — SQLite WAL `TaskStore` (Baselines A, B, C), `ArtifactStore`, `RecordStore`, and minimal sinks (`sqlite`, `json`, `markdown`).
- **Slice 2**: `capabilities/` layer — `http` (`httpx` + proxy + retry + rate_limit + circuit breaker), `CapabilityContext` gated proxy, and `plugin_loader`.
- **Slice 3**: `runtime/` — Minimal CLI (`ygg`), `Graph` & `Watch` workers, validated with Target A (static HTML) and Target B (paginated JSON API).
- **Slice 4**: Heavy capabilities (`browser` via Playwright, `media` worker + resumable download), validated with Target C (dynamic page) and Target D (large file + cross-worker dispatch) + fault-injection suite.
- **Slice 5**: `exporter/` commercial packager + Excel/CSV sinks + clean-environment export smoke test.

## Active Slice Scope (Next: Slice 4)
- Slice 3 (now complete) touched: `src/yggdrasil/runtime/**` (workers/_dispatch, workers/graph,
  workers/watch, cli), `sites/target_static_html/**`, `sites/target_paginated_api/**`,
  `tests/runtime/**`, `tests/integration/**`, `HANDOFF.md`.
- Forbidden in Slice 3 (respected): Playwright/browser capability, `workers/media`, `exporter/`;
  `contracts/`, `storage/`, `capabilities/` untouched.
- Next (Slice 4): heavy capabilities — `browser` via Playwright, `media` worker + resumable
  download, validated with Target C (dynamic page) and Target D (large file + cross-worker
  dispatch) + fault-injection suite.

## Acceptance Criteria for Slice 0
1. `pip install -e ".[dev]"` succeeds inside Conda env `Yggdrasil`. ✅
2. `pytest -q` passes all contract tests and AST boundary tests (including negative tests proving forbidden imports are caught). ✅ (21 passed)
3. `ygg --help` executes cleanly and prints placeholder CLI help. ✅
4. `git status` is clean after atomic commit. ⏳ awaiting user confirmation to commit.
