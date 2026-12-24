"""CapabilityContext Protocol and manifest-gated wrapper.

Exposes declared capabilities (``http``, ``browser``, ``proxy``,
``rate_limit``, ``retry``, ``auth``, ``artifact_writer``). Accessing any
capability NOT listed in ``manifest.yaml`` MUST raise
:class:`~yggdrasil.contracts.errors.CapabilityNotDeclaredError` at runtime.
"""

from __future__ import annotations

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


class GatedCapabilityContext:
    """Enforces manifest capability declarations at runtime.

    Accessing a capability that is not declared in the site manifest raises
    :class:`~yggdrasil.contracts.errors.CapabilityNotDeclaredError`.
    """

    def __init__(self, declared: list[str] | None = None) -> None:
        self._declared: frozenset[str] = frozenset(declared or [])

    def __getattr__(self, name: str) -> Any:
        if name in CAPABILITY_NAMES:
            if name not in self._declared:
                raise CapabilityNotDeclaredError(
                    f"Capability {name!r} is not declared in manifest.yaml"
                )
            return CapabilityHandle(name)
        raise AttributeError(f"Unknown capability: {name!r}")
