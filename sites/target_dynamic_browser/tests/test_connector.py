"""Offline unit tests for the dynamic-browser target (Mock backend, no Chromium).

The connector must drive the injected fake browser backend and MUST NOT import
``playwright`` itself — both behaviour and the AST red line are asserted here.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest

from yggdrasil.capabilities.browser import FakeBrowserBackend
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_and_assemble

SITE_DIR = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 1, tzinfo=UTC)
PAGE = "https://dynamic.test/list"

INITIAL = (
    "<html><body><ul id='items'>"
    '<li class="item" data-id="a"><a href="https://dynamic.test/a">Alpha</a></li>'
    '<li class="item" data-id="b"><a href="https://dynamic.test/b">Beta</a></li>'
    "</ul><button id='load-more'>load more</button></body></html>"
)
AFTER_MORE = INITIAL.replace(
    "</ul>",
    '<li class="item" data-id="c"><a href="https://dynamic.test/c">Gamma</a></li>'
    '<li class="item" data-id="d"><a href="https://dynamic.test/d">Delta</a></li></ul>',
)


def _task() -> Task:
    return Task(
        task_id="t1",
        site_id="target_dynamic_browser",
        worker_type="graph",
        action="render_page",
        target_url=PAGE,
        params={},
        idempotency_key="page:" + PAGE,
        priority=50,
        next_run_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


def _ctx():
    backend = FakeBrowserBackend(
        pages={PAGE: {"initial": INITIAL, "after_clicks": {"#load-more": AFTER_MORE}}}
    )
    _, plugin, ctx = load_and_assemble(
        SITE_DIR.parent, "target_dynamic_browser", browser_backend=backend
    )
    return plugin["connector"], ctx, backend


def test_connector_renders_clicks_load_more_and_extracts_all_items() -> None:
    connector, ctx, backend = _ctx()
    result = connector.run(_task(), ctx)

    assert len(result.records) == 4  # 2 initial + 2 revealed by the click
    ids = sorted(record.data["id"] for record in result.records)
    assert ids == ["a", "b", "c", "d"]
    titles = {record.data["id"]: record.data["title"] for record in result.records}
    assert titles["d"] == "Delta"
    # The plugin drove the browser through ctx — never imported playwright itself.
    assert backend.clicks == [(PAGE, "#load-more")]
    assert any("wait:#items" in action for action in backend.actions)


def test_connector_source_never_imports_playwright() -> None:
    """AST red line: sites must not import playwright (per 10-architecture.md)."""
    source = (SITE_DIR / "connector.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name == "playwright" for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "playwright"


def test_browser_capability_is_gated_by_manifest() -> None:
    """A plugin that does not declare browser cannot reach it via ctx."""
    _, plugin, ctx = load_and_assemble(SITE_DIR.parent, "target_static_html")
    with pytest.raises(Exception):  # noqa: B017 - CapabilityNotDeclaredError expected
        _ = ctx.browser
    assert plugin["manifest"].site_id == "target_static_html"
