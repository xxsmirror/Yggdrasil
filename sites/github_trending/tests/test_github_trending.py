"""Offline tests for the github_trending lite plugin."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from yggdrasil.contracts.artifact import Artifact
from yggdrasil.runtime.plugin_loader import load_plugin

SITES_DIR = Path(__file__).resolve().parents[1]
parse = load_plugin(SITES_DIR.parent, "github_trending")["parser"].parse

TRENDING_HTML = b"""<!doctype html>
<html><body>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/ocrmypdf/ocrmypdf"><span class="text-normal">ocrmypdf /</span> ocrmypdf</a>
  </h2>
  <p class="col-9 color-fg-muted my-1 pr-4">Add an OCR text layer to scanned PDFs.</p>
  <div class="f6 color-fg-muted mt-2">
    <a href="/ocrmypdf/ocrmypdf/stargazers">9,812</a>
    <a href="/ocrmypdf/ocrmypdf/forks">412</a>
    <span itemprop="programmingLanguage">Python</span>
  </div>
  <span class="d-inline-block float-sm-right">623 stars today</span>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/astral-sh/ruff"><span class="text-normal">astral-sh /</span> ruff</a>
  </h2>
  <p class="col-9 color-fg-muted my-1 pr-4">An extremely fast Python linter &amp; formatter.</p>
  <div class="f6 color-fg-muted mt-2">
    <a href="/astral-sh/ruff/stargazers">38,104</a>
    <a href="/astral-sh/ruff/forks">1,932</a>
    <span itemprop="programmingLanguage">Rust</span>
  </div>
  <span class="d-inline-block float-sm-right">318 stars today</span>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/example/notes"><span class="text-normal">example /</span> notes</a>
  </h2>
  <div class="f6 color-fg-muted mt-2">
    <a href="/example/notes/stargazers">120</a>
    <a href="/example/notes/forks">7</a>
  </div>
  <span class="d-inline-block float-sm-right">45 stars today</span>
</article>
<article class="Box-row">
  <h2 class="h3 lh-condensed">
    <a href="/astral-sh/ruff"><span class="text-normal">astral-sh /</span> ruff</a>
  </h2>
  <span class="d-inline-block float-sm-right">318 stars today</span>
</article>
</body></html>"""


def _artifact(raw_bytes: bytes) -> Artifact:
    return Artifact(
        artifact_id="art-gh-trending",
        site_id="github_trending",
        task_id="task-gh-trending",
        source_url="https://github.com/trending?since=daily",
        content_type="text/html",
        http_status=200,
        content_hash=hashlib.sha256(raw_bytes).hexdigest(),
        byte_size=len(raw_bytes),
        storage_uri="artifacts/github_trending/art-gh-trending.html",
        fetched_at=datetime.now(UTC),
    )


@pytest.fixture
def site_id() -> str:
    return 'github_trending'


def test_plugin_loads(site_id: str) -> None:
    plugin = load_plugin(SITES_DIR.parent, site_id)
    assert plugin["manifest"].site_id == site_id
    assert plugin["manifest"].schedules[0].interval_seconds == 21600


def test_lite_has_parser(site_id: str) -> None:
    plugin = load_plugin(SITES_DIR.parent, site_id)
    assert plugin["parser"] is not None


def test_no_forbidden_imports(site_id: str) -> None:
    """Generated plugin stays inside the AST import boundary."""
    linter_path = SITES_DIR.parent.parent / "tests" / "architecture" / "_linter.py"
    spec = importlib.util.spec_from_file_location("_site_linter", linter_path)
    assert spec is not None and spec.loader is not None
    linter = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = linter
    spec.loader.exec_module(linter)
    scan_file = linter.scan_file

    for name in ("parser.py", "connector.py"):
        path = SITES_DIR.parent / site_id / name
        if path.is_file():
            assert scan_file(path.resolve()) == []


def test_parse_trending_html() -> None:
    result = parse(_artifact(TRENDING_HTML), TRENDING_HTML)
    records = result.records
    assert len(records) == 3
    assert [r.data["rank"] for r in records] == [1, 2, 3]
    assert [r.entity_key for r in records] == [
        "gh:ocrmypdf/ocrmypdf",
        "gh:astral-sh/ruff",
        "gh:example/notes",
    ]

    required = {
        "board", "rank", "title", "url", "metric_name", "metric_value",
        "summary", "tags", "extra",
    }
    for record, expected_stars in zip(records, (623, 318, 45), strict=True):
        assert record.schema_id == "ranking.item"
        assert record.schema_version == "1.0"
        assert len(record.content_hash) == 64
        assert required <= set(record.data)
        assert record.data["board"] == "daily"
        assert record.data["metric_name"] == "stars_today"
        assert record.data["metric_value"] == expected_stars
        assert isinstance(record.data["metric_value"], int)
        assert isinstance(record.data["tags"], list)
        assert isinstance(record.data["extra"], dict)
        assert "total_stars" in record.data["extra"]
        assert "forks" in record.data["extra"]

    assert records[0].data["tags"] == ["Python"]
    assert records[0].data["extra"]["total_stars"] == 9812
    assert records[0].data["extra"]["forks"] == 412
    assert records[0].data["summary"] == "Add an OCR text layer to scanned PDFs."
    assert records[1].data["tags"] == ["Rust"]
    assert records[1].data["summary"] == "An extremely fast Python linter & formatter."
    assert records[2].data["tags"] == []
    assert records[2].data["summary"] == ""
    assert len({r.content_hash for r in records}) == 3
