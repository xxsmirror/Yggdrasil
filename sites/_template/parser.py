"""Minimal site plugin example.

All network, browser, proxy, or external binary access MUST go through the
runtime-injected ``ctx`` (``CapabilityContext``). This module MUST NOT import
``httpx``, ``sqlite3``, or any other forbidden dependency directly.
"""

from __future__ import annotations

from typing import Any

from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.plugin import PluginResult


def run(ctx: GatedCapabilityContext, task: dict[str, Any]) -> PluginResult:
    """Example plugin entrypoint.

    Demonstrates that declared capabilities are accessible while undeclared
    ones raise :class:`CapabilityNotDeclaredError` at runtime.
    """
    _http = ctx.http  # declared in manifest.yaml -> OK
    return PluginResult()
