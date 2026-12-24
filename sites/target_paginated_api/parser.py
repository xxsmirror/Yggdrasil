"""Minimal parser for the paginated JSON API site (full mode).

In ``full`` mode the connector drives acquisition; the parser is required by the
loader but unused at runtime. Kept intentionally trivial.
"""

from __future__ import annotations

from yggdrasil.contracts.plugin import PluginResult


def parse(artifact, raw_bytes: bytes) -> PluginResult:
    """Unused in full mode; returns an empty result envelope."""
    return PluginResult()
