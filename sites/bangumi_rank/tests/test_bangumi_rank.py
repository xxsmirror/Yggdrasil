"""Offline tests for the bangumi_rank lite plugin."""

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
ROOT = SITES_DIR.parent.parent
parse = load_plugin(SITES_DIR.parent, "bangumi_rank")["parser"].parse

# Condensed sample following the real bgm.tv rank HTML structure:
# h3 > a.l (Chinese title) + small.grey (original title),
# span.rank > small + number, p.rateInfo > small.fade (rating) + span.tip_j,
# and p.info.tip (metadata / intro line).
BANGUMI_HTML = """<!doctype html>
<html><body>
<ul id="browserItemList" class="browserFull browser-list ">
<li id="item_876" class="item odd clearit">
  <a href="/subject/876" class="subjectCover cover ll coverPortrait"><span class="image"><img src="cover1.jpg" /></span></a>
  <div class="inner">
    <h3><a href="/subject/876" class="l">CLANNAD 〜AFTER STORY〜</a></h3>
    <span class="rank"><small>Rank </small>1</span>
    <p class="info tip">24话 / 2008年10月2日 / 石原立也 / Key/VISUAL ARTS</p>
    <p class="rateInfo">
      <span class="starstop-s"><span class="starlight stars9"></span></span>
      <small class="fade">9.2</small> <span class="tip_j">(32504人评分)</span>
    </p>
  </div>
</li>
<li id="item_326" class="item even clearit">
  <a href="/subject/326" class="subjectCover cover ll coverPortrait"><span class="image"><img src="cover2.jpg" /></span></a>
  <div class="inner">
    <h3><a href="/subject/326" class="l">攻壳机动队 S.A.C. 2nd GIG</a> <small class="grey">攻殻機動隊 S.A.C. 2nd GIG</small></h3>
    <span class="rank"><small>Rank </small>2</span>
    <p class="info tip">26话 / 2004年1月1日 / 神山健治 / 士郎正宗</p>
    <p class="rateInfo">
      <span class="starstop-s"><span class="starlight stars9"></span></span>
      <small class="fade">9.2</small> <span class="tip_j">(10367人评分)</span>
    </p>
  </div>
</li>
<li id="item_390008" class="item odd clearit">
  <a href="/subject/390008" class="subjectCover cover ll coverPortrait"><span class="image"><img src="cover3.jpg" /></span></a>
  <div class="inner">
    <h3><a href="/subject/390008" class="l">emon / 测试条目</a></h3>
    <span class="rank"><small>Rank </small>3</span>
    <p class="info tip">12话 / 2026年1月1日</p>
    <p class="rateInfo"><span class="tip_j">(12人评分)</span></p>
  </div>
</li>
</ul>
</body></html>""".encode()


def _artifact(raw_bytes: bytes) -> Artifact:
    return Artifact(
        artifact_id="art-bgm-rank",
        site_id="bangumi_rank",
        task_id="task-bgm-rank",
        source_url="https://bgm.tv/anime/browser?sort=rank&page=1",
        content_type="text/html",
        http_status=200,
        content_hash=hashlib.sha256(raw_bytes).hexdigest(),
        byte_size=len(raw_bytes),
        storage_uri="artifacts/bangumi_rank/art-bgm-rank.html",
        fetched_at=datetime.now(UTC),
    )


@pytest.fixture
def site_id() -> str:
    return 'bangumi_rank'


def test_plugin_loads(site_id: str) -> None:
    plugin = load_plugin(SITES_DIR.parent, site_id)
    manifest = plugin["manifest"]
    assert manifest.site_id == site_id
    assert manifest.schedules[0].interval_seconds == 86400
    assert manifest.rate_limit.requests_per_minute == 10
    assert manifest.rate_limit.max_concurrency == 1


def test_lite_has_parser(site_id: str) -> None:
    plugin = load_plugin(SITES_DIR.parent, site_id)
    assert plugin["parser"] is not None


def test_no_forbidden_imports(site_id: str) -> None:
    """Generated plugin stays inside the AST import boundary."""
    linter_path = ROOT / "tests" / "architecture" / "_linter.py"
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


def test_parse_bangumi_html() -> None:
    result = parse(_artifact(BANGUMI_HTML), BANGUMI_HTML)
    records = result.records
    assert len(records) == 3
    assert [r.data["rank"] for r in records] == [1, 2, 3]
    assert [r.entity_key for r in records] == [
        "bgm:subject:876",
        "bgm:subject:326",
        "bgm:subject:390008",
    ]

    required = {
        "board", "rank", "title", "url", "metric_name", "metric_value",
        "summary", "tags", "extra",
    }
    for record in records:
        assert record.schema_id == "ranking.item"
        assert record.schema_version == "1.0"
        assert len(record.content_hash) == 64
        assert required <= set(record.data)
        assert record.data["board"] == "rank"
        assert record.data["metric_name"] == "rating"
        assert isinstance(record.data["metric_value"], float)
        assert isinstance(record.data["tags"], list)
        assert isinstance(record.data["extra"], dict)
        original = record.data["extra"]["original_title"]
        if original:
            assert original not in record.data["title"]

    first = records[0]
    assert first.data["title"] == "CLANNAD 〜AFTER STORY〜"
    assert first.data["url"] == "https://bgm.tv/subject/876"
    assert first.data["metric_value"] == 9.2
    assert first.data["summary"] == "24话 / 2008年10月2日 / 石原立也 / Key/VISUAL ARTS"
    assert first.data["extra"]["original_title"] == ""
    assert first.data["extra"]["rating_count"] == 32504
    assert first.data["extra"]["rating_missing"] is False

    second = records[1]
    assert second.data["title"] == "攻壳机动队 S.A.C. 2nd GIG"
    assert second.data["extra"]["original_title"] == "攻殻機動隊 S.A.C. 2nd GIG"
    assert second.data["metric_value"] == 9.2
    assert second.data["extra"]["rating_count"] == 10367
    assert "26话 / 2004年1月1日" in second.data["summary"]

    no_rating = records[2]
    assert no_rating.data["title"] == "emon / 测试条目"
    assert no_rating.data["metric_value"] == 0.0
    assert no_rating.data["summary"] == "12话 / 2026年1月1日"
    assert no_rating.data["extra"]["rating_count"] == 12
    assert no_rating.data["extra"]["rating_missing"] is True


def test_parse_is_stable() -> None:
    artifact = _artifact(BANGUMI_HTML)
    first = parse(artifact, BANGUMI_HTML)
    second = parse(artifact, BANGUMI_HTML)
    assert [r.data for r in first.records] == [r.data for r in second.records]
    assert [r.entity_key for r in first.records] == [r.entity_key for r in second.records]
    assert [r.content_hash for r in first.records] == [r.content_hash for r in second.records]
