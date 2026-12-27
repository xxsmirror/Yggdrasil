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

import importlib.machinery
import importlib.util
import re
import sys
import threading
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.errors import SitePluginError
from yggdrasil.contracts.plugin import SiteManifest

if TYPE_CHECKING:
    from yggdrasil.capabilities.rate_limit import Clock, RateLimiter, Sleeper
    from yggdrasil.capabilities.retry import CircuitBreaker
    from yggdrasil.contracts.plugin import RateLimit

MANIFEST_NAME = "manifest.yaml"
PARSER_NAME = "parser.py"
CONNECTOR_NAME = "connector.py"

# site_id must be a valid identifier segment: alphanumeric + underscore + hyphen,
# no path separators, no ".." traversal.
_SITE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


@dataclass(frozen=True)
class SiteLimiters:
    """Per-site pair of shared :class:`RateLimiter` and :class:`CircuitBreaker`."""

    rate_limiter: RateLimiter
    breaker: CircuitBreaker


class SiteLimiterRegistry:
    """Thread-safe per-site cache of rate limiters and circuit breakers.

    One registry is shared by every thread of a worker pool. Tasks targeting
    different ``site_id`` values receive distinct instances (full parallel
    throughput), while tasks targeting the same site share the exact same token
    bucket, concurrency semaphore and circuit-breaker state — preventing a
    pool from overwhelming a single target site.
    """

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
        breaker: dict[str, Any] | None = None,
    ) -> None:
        self._clock = clock
        self._sleeper = sleeper
        self._breaker_kwargs = dict(breaker or {})
        self._lock = threading.Lock()
        self._entries: dict[str, SiteLimiters] = {}

    def get(self, site_id: str, rate: RateLimit) -> SiteLimiters:
        """Return the shared limiter + breaker for ``site_id``, creating once."""
        with self._lock:
            entry = self._entries.get(site_id)
            if entry is None:
                # Lazy imports keep plugin_loader importable in trimmed export
                # packages that may not include any capability modules.
                from yggdrasil.capabilities.rate_limit import RateLimiter
                from yggdrasil.capabilities.retry import CircuitBreaker

                entry = SiteLimiters(
                    rate_limiter=RateLimiter(
                        rate.requests_per_minute,
                        rate.max_concurrency,
                        clock=self._clock,
                        sleeper=self._sleeper,
                    ),
                    breaker=CircuitBreaker(
                        **self._breaker_kwargs, clock=self._clock, sleeper=self._sleeper
                    ),
                )
                self._entries[site_id] = entry
            return entry

    def site_ids(self) -> list[str]:
        """Return a snapshot of registered site ids."""
        with self._lock:
            return list(self._entries)


# Context-local active registry: worker loops install their shared registry
# here so existing worker code (which calls load_and_assemble without knowing
# about pools) transparently binds to the same per-site limiters.
_ACTIVE_SITE_LIMITER_REGISTRY: ContextVar[SiteLimiterRegistry | None] = ContextVar(
    "ygg_active_site_limiter_registry", default=None
)


def set_active_site_limiter_registry(
    registry: SiteLimiterRegistry | None,
) -> Token[SiteLimiterRegistry | None]:
    """Install ``registry`` for the calling thread/context; return a reset token."""
    return _ACTIVE_SITE_LIMITER_REGISTRY.set(registry)


def reset_active_site_limiter_registry(
    token: Token[SiteLimiterRegistry | None],
) -> None:
    """Restore the previous active registry using ``token``."""
    _ACTIVE_SITE_LIMITER_REGISTRY.reset(token)


def _bind_shared_limiters(client: Any, limiters: SiteLimiters) -> None:
    """Bind registry-owned limiter + breaker onto an existing HTTPClient.

    ``HTTPClient`` constructs its own limiter/breaker in ``__init__``; rebinding
    these two attributes lets every thread's HTTP client honour the shared
    per-site budget and circuit state without changing the HTTPClient API.
    """
    client._rate_limiter = limiters.rate_limiter
    client._breaker = limiters.breaker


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


def _site_package_name(site_id: str) -> str:
    return f"_ygg_site_{site_id}"


def _ensure_site_package(base: Path, site_id: str) -> str:
    """Register a synthetic package rooted at ``sites/<site_id>/``.

    Loading ``connector.py`` / ``parser.py`` inside this package lets plugins
    split actions across sibling files and use standard relative imports
    (``from .rank import ...``, ``from . import _common``) without touching
    ``sys.path`` or colliding with other sites' modules.
    """
    pkg_name = _site_package_name(site_id)
    resolved = str(base.resolve())
    pkg = sys.modules.get(pkg_name)
    if pkg is None:
        spec = importlib.machinery.ModuleSpec(pkg_name, loader=None, is_package=True)
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg
    pkg.__path__ = [resolved]  # type: ignore[attr-defined]
    pkg.__package__ = pkg_name
    return pkg_name


def _load_module(path: Path, site_id: str, module_name: str, *, base: Path | None = None) -> Any:
    """Dynamically load a site submodule from ``path`` via importlib.

    When ``base`` (the site directory) is given, ``module_name`` is loaded as a
    submodule of the site's synthetic package so relative imports resolve.
    """
    if not path.is_file():
        raise SitePluginError(f"required module {path} not found for site {site_id!r}")
    if base is not None:
        pkg_name = _ensure_site_package(base, site_id)
        module_name = f"{pkg_name}.{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise SitePluginError(f"cannot load module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)  # type: ignore[union-attr]
    except Exception:
        sys.modules.pop(module_name, None)
        raise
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

    # Evict cached submodules from any earlier load of this site_id (e.g. tests
    # pointing at different tmp directories) so sibling imports stay fresh.
    prefix = f"{_site_package_name(site_id)}."
    for cached in [k for k in sys.modules if k.startswith(prefix)]:
        sys.modules.pop(cached, None)

    # parser.py is required for `lite` sites; for `full` sites it is optional
    # (the connector is the entry point), so a full plugin no longer needs a
    # throwaway empty parser shell.
    parser: Any | None = None
    if (base / PARSER_NAME).is_file():
        parser = _load_module(base / PARSER_NAME, site_id, f"_site_{site_id}_parser", base=base)
    elif manifest.mode != "full":
        raise SitePluginError(
            f"parser.py is required for lite site {site_id!r} but was not found"
        )

    need_connector = manifest.mode == "full" if require_connector is None else require_connector
    connector: Any | None = None
    if need_connector:
        connector = _load_module(base / CONNECTOR_NAME, site_id, f"_site_{site_id}_connector", base=base)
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
    site_limiter_registry: SiteLimiterRegistry | None = None,
) -> GatedCapabilityContext:
    """Assemble real capability instances into a gated context for ``manifest``.

    Only capabilities declared in ``manifest.capabilities`` are wired; any
    other capability access still raises :class:`CapabilityNotDeclaredError`.
    ``artifact_writer`` is injected as a callback (dependency inversion) so the
    capabilities layer never imports storage. ``browser_backend`` lets tests
    inject a fake browser (no Chromium); when omitted the real Playwright
    backend is used but ``playwright`` is only imported on first use.

    ``site_limiter_registry`` (or the thread-local active registry installed by
    :func:`run_worker_pool`) supplies the shared per-site ``RateLimiter`` and
    ``CircuitBreaker`` so concurrent threads never bypass a site's limits.
    """
    from yggdrasil.capabilities.auth import CredentialProvider
    from yggdrasil.capabilities.http import HTTPClient
    from yggdrasil.capabilities.proxy import sanitize_headers
    from yggdrasil.capabilities.rate_limit import RateLimiter
    from yggdrasil.capabilities.retry import CircuitBreaker, RetryPolicy

    rate = manifest.rate_limit
    registry = site_limiter_registry or _ACTIVE_SITE_LIMITER_REGISTRY.get()
    limiters = registry.get(manifest.site_id, rate) if registry is not None else None
    providers: dict[str, Callable[[], Any]] = {}

    if "http" in manifest.capabilities:
        client = http_client or HTTPClient(
            requests_per_minute=rate.requests_per_minute,
            max_concurrency=rate.max_concurrency,
            clock=clock,
            sleeper=sleeper,
            proxy_mode=manifest.proxy_mode,
        )
        if limiters is not None:
            _bind_shared_limiters(client, limiters)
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
        limiter = (
            limiters.rate_limiter
            if limiters is not None
            else RateLimiter(
                rate.requests_per_minute, rate.max_concurrency, clock=clock, sleeper=sleeper
            )
        )
        providers["rate_limit"] = lambda: limiter

    if "retry" in manifest.capabilities:
        policy = RetryPolicy(clock=clock, sleeper=sleeper)
        breaker = (
            limiters.breaker
            if limiters is not None
            else CircuitBreaker(clock=clock, sleeper=sleeper)
        )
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
    site_limiter_registry: SiteLimiterRegistry | None = None,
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
        site_limiter_registry=site_limiter_registry,
    )
    return plugin["manifest"], plugin, ctx
