"""CapabilityContext Protocol and manifest-gated wrapper.

Exposes declared capabilities (``http``, ``browser``, ``proxy``,
``rate_limit``, ``retry``, ``auth``, ``artifact_writer``). Accessing any
capability NOT listed in ``manifest.yaml`` MUST raise
:class:`~yggdrasil.contracts.errors.CapabilityNotDeclaredError` at runtime.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from yggdrasil.contracts.errors import CapabilityNotDeclaredError

CAPABILITY_NAMES = (
    "http",
    "browser",
    "proxy",
    "rate_limit",
    "retry",
    "auth",
    "artifact_writer",
)


class CapabilityHandle:
    """Placeholder handle for a declared capability.

    Concrete capability implementations land in later slices; this handle
    lets Slice 0 verify gating behaviour without pulling in heavy deps.
    """

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"CapabilityHandle({self.name!r})"


@runtime_checkable
class CapabilityContext(Protocol):
    """Runtime-injected capability accessor exposed to site plugins."""

    def http(self) -> Any: ...
    def browser(self) -> Any: ...
    def proxy(self) -> Any: ...
    def rate_limit(self) -> Any: ...
    def retry(self) -> Any: ...
    def auth(self) -> Any: ...
    def artifact_writer(self) -> Any: ...


@runtime_checkable
class BrowserCookiePort(Protocol):
    """Session-handoff contract between the browser and HTTP capabilities.

    A browser backend (login flow) exports its session cookies via
    :meth:`export_cookies`; those cookies are then handed to an
    :class:`~yggdrasil.capabilities.http.HTTPClient` via ``cookies=`` so a
    subsequent HTTP request reuses the authenticated session. Symmetric
    :meth:`set_cookies` lets HTTP inject cookies into a browser session.
    """

    def export_cookies(self) -> dict[str, str]: ...
    def set_cookies(self, cookies: dict[str, str]) -> None: ...


class GatedCapabilityContext:
    """Enforces manifest capability declarations at runtime.

    Accessing a capability that is not declared in the site manifest raises
    :class:`~yggdrasil.contracts.errors.CapabilityNotDeclaredError`.

    An optional ``providers`` mapping (name -> factory/callable) may inject
    *real* capability instances for declared capabilities; when a provider is
    absent the placeholder :class:`CapabilityHandle` is returned. This keeps
    the contracts layer decoupled from concrete capability implementations
    while allowing the runtime layer to wire real tools in (dependency
    inversion).
    """

    def __init__(
        self,
        declared: list[str] | None = None,
        *,
        providers: Mapping[str, Any] | None = None,
    ) -> None:
        self._declared: frozenset[str] = frozenset(declared or [])
        self._providers: Mapping[str, Any] = dict(providers or {})

    def __getattr__(self, name: str) -> Any:
        if name in CAPABILITY_NAMES:
            if name not in self._declared:
                raise CapabilityNotDeclaredError(
                    f"Capability {name!r} is not declared in manifest.yaml"
                )
            provider = self._providers.get(name)
            if provider is not None:
                return provider()
            return CapabilityHandle(name)
        raise AttributeError(f"Unknown capability: {name!r}")

