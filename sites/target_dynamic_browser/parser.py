"""Parser for the dynamic-browser knowledge site (lite fallback).

The site runs in ``mode: full`` — its real acquisition path is the browser
connector — but the plugin loader requires ``parser.py`` to exist for every
mode, so this module provides the lite-mode contract skeleton. All browser
access happens through the runtime-injected ``ctx.browser``; this module MUST
NOT import ``playwright`` or any forbidden dependency.
"""

from __future__ import annotations

from yggdrasil.contracts.plugin import PluginResult


def parse(artifact, raw_bytes: bytes) -> PluginResult:
    """Lite-mode stub: the full browser connector drives this site instead."""
    return PluginResult()
