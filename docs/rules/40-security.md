# 40 — Security, Proxies & Export Hygiene

## Secrets & Configuration
- NEVER hardcode API keys, passwords, cookies, session tokens, proxy URLs, or personal file paths in source code or `manifest.yaml`.
- Load all runtime secrets and local environment overrides exclusively from environment variables / `.env` (documented in `.env.example`).

## Data Isolation & Export Safety
- Runtime data directory (`YGG_DATA_DIR`) stores SQLite DBs, raw artifacts, cookies, and logs. It MUST remain in `.gitignore`.
- `yggdrasil.exporter` MUST strictly exclude `.env`, `.git`, `tests/`, any `*.db` / `*.sqlite*`, cookie jars, logs, and `YGG_DATA_DIR` when building commercial client packages.

## Respectful Acquisition & Circuit Breaking
- Every site plugin MUST declare explicit `rate_limit` settings in `manifest.yaml`.
- HTTP and Browser capabilities MUST fail fast or trigger circuit-breaking on repeated `403`, `429`, or authentication expiry rather than entering uncontrolled retry loops.
- Log sanitization: strip `Authorization`, `Cookie`, and `Set-Cookie` headers before writing errors or events to disk.