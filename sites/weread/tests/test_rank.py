"""Offline tests for WeRead poll_rising / poll_all."""

from __future__ import annotations

import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest
from yggdrasil.contracts.errors import CapabilityNotDeclaredError
from yggdrasil.runtime.plugin_loader import load_plugin
from yggdrasil.testing import (
    FakeHTTPTransport,
    FakeResponse,
    make_test_context,
    run_watch_once,
)

SITES_ROOT = Path(__file__).resolve().parents[2]
SITE_ID = "weread"
URL_RISING = "https://weread.qq.com/web/bookListInCategory/rising?rank=1"
URL_ALL = "https://weread.qq.com/web/bookListInCategory/all?rank=1"


def _payload(books: list[dict]) -> bytes:
    return FakeResponse(
        {"errCode": 0, "books": books}, content_type="application/json"
    ).content


def _entry(
    book_id: str,
    title: str,
    new_rating=None,
    reading_count=12345,
    category="文学-小说/经典",
    **extra,
) -> dict:
    book_info = {
        "bookId": book_id,
        "title": title,
        "author": "作者甲",
        "translator": "译者乙",
        "publisher": "测试出版社",
        "publishTime": "2024-01-01",
        "category": category,
        "cover": "https://cdn.example/cover.jpg",
        "newRating": new_rating,
        "newRatingCount": 321,
        "intro": "简" * 250,
    }
    book_info.update(extra.pop("book_info_overrides", {}))
    return {
        "bookInfo": book_info,
        "readingCount": reading_count,
        "searchIdx": extra.get("search_idx", 1),
    }


def _task(action: str, target_url: str, board: str) -> SimpleNamespace:
    return SimpleNamespace(
        site_id=SITE_ID,
        task_id="test-task-1",
        action=action,
        target_url=target_url,
        params={"board": board},
    )


def test_poll_rising_fields_impersonate_and_capability_gating():
    body = _payload([_entry("b1", "三体 / 典藏", new_rating=925)])
    fake = FakeHTTPTransport()
    fake.add(URL_RISING, body, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    plugin = load_plugin(SITES_ROOT, SITE_ID)["connector"]

    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser

    result = plugin.run(_task("poll_rising", URL_RISING, "rising"), ctx)

    assert len(result.artifacts) == 1
    assert result.artifacts[0].artifact_id
    assert len(result.records) == 1
    rec = result.records[0]
    assert rec.schema_id == "ranking.item"
    assert rec.schema_version == "1.0"
    assert rec.entity_key == "weread:book:b1"
    assert len(rec.content_hash) == 64
    assert rec.artifact_id == result.artifacts[0].artifact_id

    data = rec.data
    assert data["board"] == "rising"
    assert data["rank"] == 1
    assert data["title"] == "三体 / 典藏"
    assert data["url"] == (
        "https://weread.qq.com/web/search/books?keyword="
        + urllib.parse.quote("三体 / 典藏")
    )
    assert data["metric_name"] == "recommend_pct"
    assert data["metric_value"] == 92.5
    assert data["summary"] == "作者: 作者甲 | 推荐值 92.5% | 在读 12345"
    assert data["tags"] == ["文学", "小说", "经典", "飙升榜"]
    assert len(data["extra"]["intro"]) == 200
    assert data["extra"]["new_rating"] == 925
    assert data["extra"]["reading_count"] == 12345

    assert fake.calls[0]["impersonate"] == "chrome"
    headers = fake.calls[0]["headers"]
    assert headers["Referer"] == "https://weread.qq.com/web/category/rising"
    assert headers["Accept-Language"] == "zh-CN,zh;q=0.9"
    assert headers["User-Agent"]


def test_poll_all_dedup_no_rating_and_api_url():
    explicit_url = "https://weread.qq.com/web/reader/abc123"
    books = [
        _entry("b1", "无评分书", new_rating=0, category="心理/成长"),
        _entry("b1", "重复书应忽略", new_rating=888),
        _entry(
            "b2",
            "接口带链接的书",
            new_rating=None,
            reading_count=None,
            book_info_overrides={"url": explicit_url, "category": "历史"},
        ),
    ]
    fake = FakeHTTPTransport()
    fake.add(URL_ALL, _payload(books), content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    plugin = load_plugin(SITES_ROOT, SITE_ID)["connector"]

    result = plugin.run(_task("poll_all", URL_ALL, "all"), ctx)
    assert len(result.records) == 2
    r1, r2 = [rec.data for rec in result.records]

    assert r1["rank"] == 1 and r2["rank"] == 2
    assert r1["board"] == "all"
    assert r1["title"] == "无评分书"
    assert r1["metric_value"] is None
    assert r1["summary"] == "作者: 作者甲 | 在读 12345"
    assert r1["tags"] == ["心理", "成长", "总榜"]

    assert r2["title"] == "接口带链接的书"
    assert r2["url"] == explicit_url
    assert r2["metric_value"] is None
    assert r2["summary"] == "作者: 作者甲"
    assert r2["tags"] == ["历史", "总榜"]
    assert fake.calls[0]["impersonate"] == "chrome"


@pytest.mark.parametrize("err_code", [-2012, 401, 50001])
def test_errcode_nonzero_raises(err_code: int):
    body = FakeResponse(
        {"errCode": err_code, "errMsg": "invalid session"},
        content_type="application/json",
    ).content
    fake = FakeHTTPTransport()
    fake.add(URL_RISING, body, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    plugin = load_plugin(SITES_ROOT, SITE_ID)["connector"]

    with pytest.raises(RuntimeError, match=f"errCode={err_code}"):
        plugin.run(_task("poll_rising", URL_RISING, "rising"), ctx)
    assert fake.calls[0]["impersonate"] == "chrome"


def test_invalid_json_raises_value_error():
    fake = FakeHTTPTransport()
    fake.add(URL_RISING, b"<html>not json</html>", content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    plugin = load_plugin(SITES_ROOT, SITE_ID)["connector"]

    with pytest.raises(ValueError, match="not valid JSON"):
        plugin.run(_task("poll_rising", URL_RISING, "rising"), ctx)


def test_unsupported_action_raises():
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=FakeHTTPTransport())
    plugin = load_plugin(SITES_ROOT, SITE_ID)["connector"]
    with pytest.raises(ValueError, match="unsupported action"):
        plugin.run(_task("unknown", URL_RISING, "rising"), ctx)


def test_run_watch_once_artifacts_and_diff(tmp_path: Path):
    body_v1 = _payload(
        [
            _entry("b1", "书一", new_rating=900, reading_count=100),
            _entry("b2", "书二", new_rating=950, reading_count=200),
        ]
    )
    fake = FakeHTTPTransport()
    fake.add(URL_RISING, body_v1, content_type="application/json")

    r1 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_rising",
        target_url=URL_RISING,
        params={"board": "rising"},
        transport=fake,
    )
    assert r1.succeeded
    assert r1.diff_count == 2
    assert len(r1.records) == 2
    assert r1.artifact_paths
    assert r1.artifact_paths[0].read_bytes() == body_v1
    assert fake.calls[0]["impersonate"] == "chrome"

    fake.add(URL_RISING, body_v1, content_type="application/json")
    r2 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_rising",
        target_url=URL_RISING,
        params={"board": "rising"},
        transport=fake,
    )
    assert r2.succeeded
    assert r2.diff_count == 0
    assert r2.records == []
    assert r2.graph_tasks == []

    body_v2 = _payload(
        [
            _entry("b1", "书一", new_rating=910, reading_count=100),
            _entry("b2", "书二", new_rating=950, reading_count=200),
        ]
    )
    fake.add(URL_RISING, body_v2, content_type="application/json")
    r3 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_rising",
        target_url=URL_RISING,
        params={"board": "rising"},
        transport=fake,
    )
    assert r3.succeeded
    assert r3.diff_count == 1
    assert len(r3.records) == 1
    assert r3.graph_tasks == []  # fetch_details defaults to False (no zombie fetch_entity)

    body_v3 = _payload(
        [
            _entry("b1", "书一", new_rating=920, reading_count=100),
            _entry("b2", "书二", new_rating=950, reading_count=200),
        ]
    )
    fake.add(URL_RISING, body_v3, content_type="application/json")
    r4 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_rising",
        target_url=URL_RISING,
        params={"board": "rising", "fetch_details": True},
        transport=fake,
    )
    assert r4.succeeded
    assert r4.diff_count == 1
    assert len(r4.graph_tasks) == 1
