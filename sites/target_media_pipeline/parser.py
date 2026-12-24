"""Parser for the media-pipeline site (lite fallback).

The site runs in ``mode: full`` (its connector drives the graph→media flow);
``parser.py`` exists because the plugin loader requires it for every mode.
All network access happens through the runtime-injected ``ctx``; this module
MUST NOT import ``httpx``, ``sqlite3``, or any forbidden dependency.
"""

from __future__ import annotations

from yggdrasil.contracts.plugin import PluginResult


def parse(artifact, raw_bytes: bytes) -> PluginResult:
    """Lite-mode stub: the full connector drives this site instead."""
    return PluginResult()
