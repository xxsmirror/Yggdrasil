"""Offline skeleton test for site plugin 'weread'."""

from __future__ import annotations

from pathlib import Path

import pytest

from yggdrasil.runtime.plugin_loader import load_plugin

SITES_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def site_id() -> str:
    return 'weread'


def test_plugin_loads(site_id: str) -> None:
    plugin = load_plugin(SITES_DIR.parent, site_id)
    assert plugin["manifest"].site_id == site_id


def test_full_has_no_parser(site_id: str) -> None:
    plugin = load_plugin(SITES_DIR.parent, site_id)
    assert plugin["parser"] is None


def test_no_forbidden_imports(site_id: str) -> None:
    """Generated plugin stays inside the AST import boundary."""
    from tests.architecture._linter import scan_file

    for name in ("parser.py", "connector.py", "rank.py", "_common.py"):
        path = SITES_DIR.parent / site_id / name
        if path.is_file():
            assert scan_file(path) == []


