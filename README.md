# Yggdrasil

Local-first, modular personal web data acquisition infrastructure.

One monorepo, shared capabilities, zero duplicated boilerplate across sites.
Any site plugin can be exported by the `exporter` into a minimal, standalone,
client-ready Python package.

## Layout

```
src/yggdrasil/
  contracts/    # Pydantic models, Protocols, domain errors (leaf layer)
  capabilities/ # Shared tools: http, browser, proxy, rate_limit, retry, auth
  storage/      # Persistence: task_store, artifact_store, record_store, sinks
  runtime/      # Execution: cli, plugin_loader, workers (watch, graph, media)
  exporter/     # Build-time packager for standalone commercial delivery
sites/          # Site plugins (one website = one subdirectory)
```

## CLI

```powershell
ygg --help
```

## Development

```powershell
pip install -e ".[dev]"
pytest -q
```

See `docs/spec.md` and `docs/rules/` for the full specification.
