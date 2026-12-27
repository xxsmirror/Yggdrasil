"""Proxy configuration and sensitive-header sanitization.

Proxy addresses are NEVER hardcoded. They are read exclusively from
environment variables (``YGG_HTTP_PROXY`` / ``YGG_HTTPS_PROXY``) or from
explicit caller-supplied configuration, per ``docs/rules/40-security.md``.

``sanitize_headers`` strips ``Authorization``, ``Cookie`` and
``Set-Cookie`` (and other sensitive fields) before any headers are written
to disk (error logs, events, exported artifacts).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

# Environment variable names consulted for proxy overrides.
ENV_HTTP_PROXY = "YGG_HTTP_PROXY"
ENV_HTTPS_PROXY = "YGG_HTTPS_PROXY"

# Header names that MUST be scrubbed before persistence. Compared
# case-insensitively because HTTP header names are case-insensitive.
SENSITIVE_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-api-key",
        "x-auth-token",
        "api-key",
        "secret",
        "password",
    }
)

# Placeholder substituted for every sensitive header value.
_REDACTED = "***REDACTED***"


def _normalize_headers(headers: Any) -> dict[str, str]:
    """Coerce arbitrary header containers into a plain ``dict[str, str]``.

    Accepts mappings, iterables of ``(key, value)`` pairs, or objects exposing
    ``.items()`` (e.g. ``httpx.Headers``). Header names are lower-cased so
    downstream comparisons are case-insensitive.
    """
    if headers is None:
        return {}
    items: list[tuple[Any, Any]]
    if isinstance(headers, Mapping):
        items = list(headers.items())
    else:
        try:
            items = list(headers.items())  # type: ignore[attr-defined]
        except AttributeError:
            items = [(k, v) for k, v in headers]  # type: ignore[call-arg]
    out: dict[str, str] = {}
    for key, value in items:
        if key is None:
            continue
        out[str(key).lower()] = str(value)
    return out


def sanitize_headers(headers: Any) -> dict[str, str]:
    """Return a copy of ``headers`` with all sensitive fields redacted.

    Sensitive header names (see :data:`SENSITIVE_HEADERS`) are replaced with
    :data:`_REDACTED` so secrets never reach logs, events, or exports. The
    returned mapping has lower-cased keys; values are always ``str``.
    """
    normalized = _normalize_headers(headers)
    return {
        name: (_REDACTED if name in SENSITIVE_HEADERS else value)
        for name, value in normalized.items()
    }


def proxy_from_env(scheme: str = "https") -> str | None:
    """Read a proxy URL from the environment for the given scheme.

    ``scheme='http'`` consults ``YGG_HTTP_PROXY``; ``scheme='https'`` consults
    ``YGG_HTTPS_PROXY``. Blank / whitespace-only values are treated as absent.
    """
    var = ENV_HTTP_PROXY if scheme.lower() == "http" else ENV_HTTPS_PROXY
    raw = os.environ.get(var)
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def resolve_proxy(
    *,
    http_proxy: str | None = None,
    https_proxy: str | None = None,
    scheme: str = "https",
) -> str | None:
    """Resolve the effective proxy URL without hardcoding any address.

    Explicit arguments take precedence; otherwise the value is read from the
    environment (``YGG_HTTP_PROXY`` / ``YGG_HTTPS_PROXY``). Returns ``None``
    when no proxy is configured.
    """
    explicit = http_proxy if scheme.lower() == "http" else https_proxy
    if explicit is not None and explicit.strip():
        return explicit.strip()
    return proxy_from_env(scheme=scheme)


def proxy_mounts(
    *,
    http_proxy: str | None = None,
    https_proxy: str | None = None,
) -> dict[str, str]:
    """Return a scheme->proxy mapping for both http and https schemes.

    Missing schemes are omitted so callers can build ``httpx`` mounts lazily.
    """
    mounts: dict[str, str] = {}
    http = resolve_proxy(http_proxy=http_proxy, scheme="http")
    https = resolve_proxy(http_proxy=None, https_proxy=https_proxy, scheme="https")
    if http is not None:
        mounts["http://"] = http
    if https is not None:
        mounts["https://"] = https
    return mounts


def httpx_proxy_mounts(mounts: Mapping[str, str]) -> dict[str, Any]:
    """Convert a scheme->proxy-URL mapping into ``httpx.Client`` mounts.

    ``httpx`` requires ``BaseTransport`` instances in ``mounts``; passing raw
    proxy URL strings raises ``AttributeError: 'str' object has no attribute
    'handle_request'`` on the first request. ``httpx`` is imported lazily so
    this module stays loadable without the optional ``[http]`` group.
    """
    import httpx

    return {
        prefix: httpx.HTTPTransport(proxy=url)
        for prefix, url in mounts.items()
    }
