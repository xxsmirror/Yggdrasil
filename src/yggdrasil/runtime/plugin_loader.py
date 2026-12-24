"""Site plugin dynamic loading and capability-gated assembly.

Loads a site plugin purely by ``site_id`` from a given ``sites_dir`` —
NEVER via a static ``import sites.*`` (per ``docs/rules/10-architecture.md``).
The manifest is read and validated into :class:`SiteManifest`; ``parser.py``
(required for every mode) and ``connector.py`` (required for ``mode: full``)
are loaded dynamically with :mod:`importlib`. A factory wires real capability
instances (and an externally injected ``artifact_writer`` callback) into a
:class:`GatedCapabilityContext`, so undeclared capabilities still raise
:class:`CapabilityNotDeclaredError`.
"""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.errors import SitePluginError
from yggdrasil.contracts.plugin import SiteManifest

MANIFEST_NAME = "manifest.yaml"
PARSER_NAME = "parser.py"
CONNECTOR_NAME = "connector.py"

# site_id must be a valid identifier segment: alphanumeric + underscore + hyphen,
# no path separators, no ".." traversal.
_SITE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def _validate_site_id(site_id: str) -> None:
    """Reject site_id values that could escape the sites directory.

    Disallows path separators, ``..`` traversal, and any non-identifier
    characters. This prevents symlink or path-injection attacks via
    malicious site_id values.
    """
    if not site_id or ".." in site_id or "/" in site_id or "\\" in site_id:
        raise SitePluginError(
            f"invalid site_id {site_id!r}: must not contain path separators or '..'"
        )
    if not _SITE_ID_PATTERN.match(site_id):
        raise SitePluginError(
            f"invalid site_id {site_id!r}: must match [a-zA-Z0-9_-]+"
        )


def load_manifest(sites_dir: str | Path, site_id: str) -> SiteManifest:
    """Read and validate ``sites/<site_id>/manifest.yaml`` into a SiteManifest."""
    _validate_site_id(site_id)
    base = Path(sites_dir) / site_id
    manifest_path = base / MANIFEST_NAME
    if not manifest_path.is_file():
        raise SitePluginError(f"manifest.yaml not found for site {site_id!r} at {manifest_path}")
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise SitePluginError(f"invalid YAML in {manifest_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SitePluginError(
            f"manifest for {site_id!r} must be a mapping, got {type(raw).__name__}"
        )
    try:
        return SiteManifest.model_validate(raw)
    except Exception as exc:
        raise SitePluginError(f"invalid manifest for {site_id!r}: {exc}") from exc


def _load_module(path: Path, site_id: str, module_name: str) -> Any:
    """Dynamically load a site submodule from ``path`` via importlib."""
    if not path.is_file():
        raise SitePluginError(f"required module {path} not found for site {site_id!r}")
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise SitePluginError(f"cannot load module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def load_plugin(
    sites_dir: str | Path,
    site_id: str,
    *,
    require_connector: bool | None = None,
) -> dict[str, Any]:
    """Load manifest + parser (+ connector when mode is ``full``).

    Returns ``{"manifest", "parser", "connector"}``. ``require_connector``
    overrides the mode-derived requirement (used by tests).
    """
    _validate_site_id(site_id)
    manifest = load_manifest(sites_dir, site_id)
    base = Path(sites_dir) / site_id

    # parser.py is required for `lite` sites; for `full` sites it is optional
    # (the connector is the entry point), so a full plugin no longer needs a
    # throwaway empty parser shell.
    parser: Any | None = None
    if (base / PARSER_NAME).is_file():
        parser = _load_module(base / PARSER_NAME, site_id, f"_site_{site_id}_parser")
    elif manifest.mode != "full":
        raise SitePluginError(
            f"parser.py is required for lite site {site_id!r} but was not found"
        )

    need_connector = manifest.mode == "full" if require_connector is None else require_connector
    connector: Any | None = None
    if need_connector:
        connector = _load_module(base / CONNECTOR_NAME, site_id, f"_site_{site_id}_connector")
    return {"manifest": manifest, "parser": parser, "connector": connector}


def build_capability_context(
    manifest: SiteManifest,
    *,
    artifact_writer: Callable[..., Any] | None = None,
    http_client: Any | None = None,
    credentials: Any | None = None,
    clock: Any | None = None,
    sleeper: Any | None = None,
    browser_backend: Any | None = None,
    browser_proxy: str | None = None,
) -> GatedCapabilityContext:
    """Assemble real capability instances into a gated context for ``manifest``.

    Only capabilities declared in ``manifest.capabilities`` are wired; any
    other capability access still raises :class:`CapabilityNotDeclaredError`.
    ``artifact_writer`` is injected as a callback (dependency inversion) so the
    capabilities layer never imports storage. ``browser_backend`` lets tests
    inject a fake browser (no Chromium); when omitted the real Playwright
    backend is used but ``playwright`` is only imported on first use.
    """
    from yggdrasil.capabilities.auth import CredentialProvider
    from yggdrasil.capabilities.http import HTTPClient
    from yggdrasil.capabilities.proxy import sanitize_headers
    from yggdrasil.capabilities.rate_limit import RateLimiter
    from yggdrasil.capabilities.retry import CircuitBreaker, RetryPolicy

    rate = manifest.rate_limit
    providers: dict[str, Callable[[], Any]] = {}

    if "http" in manifest.capabilities:
        client = http_client or HTTPClient(
            requests_per_minute=rate.requests_per_minute,
            max_concurrency=rate.max_concurrency,
            clock=clock,
            sleeper=sleeper,
        )
        providers["http"] = lambda: client

    if "browser" in manifest.capabilities:
        from yggdrasil.capabilities.browser import BrowserCapability

        if browser_backend is not None:
            capability = BrowserCapability(backend=browser_backend, proxy=browser_proxy)
            providers["browser"] = lambda: capability
        else:
            capability = BrowserCapability(proxy=browser_proxy)
            providers["browser"] = lambda: capability

    if "proxy" in manifest.capabilities:
        providers["proxy"] = sanitize_headers

    if "rate_limit" in manifest.capabilities:
        limiter = RateLimiter(
            rate.requests_per_minute, rate.max_concurrency, clock=clock, sleeper=sleeper
        )
        providers["rate_limit"] = lambda: limiter

    if "retry" in manifest.capabilities:
        policy = RetryPolicy(clock=clock, sleeper=sleeper)
        breaker = CircuitBreaker(clock=clock, sleeper=sleeper)
        providers["retry"] = lambda: {"policy": policy, "breaker": breaker}

    if "auth" in manifest.capabilities:
        creds = credentials or CredentialProvider()
        providers["auth"] = lambda: creds

    if "artifact_writer" in manifest.capabilities:
        if artifact_writer is None:
            raise SitePluginError(
                "artifact_writer capability declared but no artifact_writer callback injected"
            )
        providers["artifact_writer"] = lambda: artifact_writer

    return GatedCapabilityContext(
        declared=list(manifest.capabilities), providers=providers
    )


def load_and_assemble(
    sites_dir: str | Path,
    site_id: str,
    *,
    artifact_writer: Callable[..., Any] | None = None,
    http_client: Any | None = None,
    credentials: Any | None = None,
    clock: Any | None = None,
    sleeper: Any | None = None,
    browser_backend: Any | None = None,
    browser_proxy: str | None = None,
) -> tuple[SiteManifest, dict[str, Any], GatedCapabilityContext]:
    """Convenience: load the plugin and build its gated capability context."""
    plugin = load_plugin(sites_dir, site_id)
    ctx = build_capability_context(
        plugin["manifest"],
        artifact_writer=artifact_writer,
        http_client=http_client,
        credentials=credentials,
        clock=clock,
        sleeper=sleeper,
        browser_backend=browser_backend,
        browser_proxy=browser_proxy,
    )
    return plugin["manifest"], plugin, ctx
