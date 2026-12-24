# 10 — Architecture & Strict Import Boundaries

Yggdrasil enforces strict unidirectional dependencies. Violations are enforced automatically by `tests/architecture/test_import_boundaries.py`.

## Directory Layout
    src/yggdrasil/
      contracts/       # Leaf layer: Pydantic models, Protocols, domain errors
      capabilities/    # Shared tools: http, browser, proxy, rate_limit, retry, auth
      storage/         # Persistence: task_store, artifact_store, record_store, sinks
      runtime/         # Execution: cli, plugin_loader, workers (watch, graph, media)
      exporter/        # Build-time packager for standalone commercial delivery
    sites/             # Site plugins (1 website = 1 subdirectory)

## Strict Dependency Matrix (Enforced by AST Linter)
1. `yggdrasil.contracts`
   - Allowed: Python stdlib, `pydantic`.
   - Forbidden: ANY import from `capabilities`, `storage`, `runtime`, `exporter`, `sites`.
   - Note: `CapabilityContext` Protocol and custom exceptions live here so plugins stay decoupled from concrete implementations.

2. `yggdrasil.capabilities.*`
   - Allowed: stdlib, `yggdrasil.contracts`, and third-party libraries belonging ONLY to that capability's optional dependency group.
   - Forbidden: importing `storage`, `runtime`, `exporter`, `sites`.
   - Sub-module isolation: `capabilities.http` MUST NOT import `playwright` or `capabilities.browser`. Heavy optional dependencies MUST be lazily imported inside their own capability module.

3. `yggdrasil.storage.*`
   - Allowed: stdlib, `yggdrasil.contracts`, and optional sink libs strictly inside their dedicated sink module (e.g., `openpyxl` only inside `storage/sinks/excel.py`).
   - Forbidden: importing `capabilities`, `runtime`, `exporter`, `sites`.

4. `yggdrasil.runtime.*`
   - Allowed: stdlib, `contracts`, `capabilities`, `storage`, and `runtime.common` / `runtime.plugin_loader`.
   - Worker isolation: `runtime.workers.watch`, `runtime.workers.graph`, and `runtime.workers.media` MUST NEVER import each other. Cross-worker coordination happens ONLY via `Task` records in `TaskStore`.
   - Dynamic loading: `runtime` MUST NEVER statically import concrete plugins from `sites.*`.
   - Forbidden: importing `exporter`.

5. `yggdrasil.exporter`
   - Build-time tool only. MUST NOT be imported by `contracts`, `capabilities`, `storage`, `runtime`, or `sites`.

6. `sites/<site_id>/*` (excluding `tests/`)
   - Allowed: stdlib, `pydantic`, `yggdrasil.contracts`, and sibling modules inside the same `<site_id>` folder.
   - STRICTLY FORBIDDEN: importing `httpx`, `curl_cffi`, `requests`, `aiohttp`, `urllib.request`, `playwright`, `selenium`, `sqlite3`, `subprocess`, `yggdrasil.capabilities`, `yggdrasil.storage`, `yggdrasil.runtime`, `yggdrasil.exporter`, or any other site under `sites/`.
   - All network, browser, proxy, or external binary access MUST go through the runtime-injected `CapabilityContext` (`ctx`).
   - **Pure in-memory stdlib is explicitly ALLOWED** for parsing/hashing/encoding only — e.g. `hashlib`, `hmac`, `base64`, `re`, `json`, `urllib.parse`, `datetime`, `collections`, `math`. What is forbidden is any *I/O*: live network (`httpx`/`curl_cffi`/`requests`/`aiohttp`/`urllib.request`), browser automation (`playwright`/`selenium`), embedded databases (`sqlite3`), or subprocesses (`subprocess`). `urllib.parse` (URL parsing) is fine; `urllib.request` (network) is not.

## Scheduling & Event Invariant
- ONLY `Task` drives execution.
- `Event` is strictly read-only (logging, audit, notifications). Workers MUST NEVER subscribe to `Event` to trigger scraping work.
- Core layers MUST NOT contain site-specific business models (e.g., specific game/industry domain fields), while generic acquisition semantics (`source_url`, `http_status`, `etag`, `content_type`) belong in `contracts`.