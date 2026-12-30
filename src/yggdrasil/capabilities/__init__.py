"""Capabilities layer: shared tools (http, browser, proxy, ...).

``markdown`` helpers are exported lazily (PEP 562) so importing this package
never drags extra modules into trimmed ``ygg-export`` deliverables that do not
declare the markdown capability.
"""

from __future__ import annotations

from typing import Any

__all__ = ["count_words", "html_to_markdown"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from yggdrasil.capabilities import markdown

        return getattr(markdown, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
