"""Offline unit tests for the Bilibili plugin (ranking + WBI + buvid3)."""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from yggdrasil.contracts.errors import CapabilityNotDeclaredError
from yggdrasil.runtime.plugin_loader import load_plugin
from yggdrasil.testing import FakeHTTPTransport, FakeResponse, make_test_context, run_watch_once

SITES_ROOT = Path(__file__).resolve().parents[2]
SITE_DIR = SITES_ROOT / "bilibili"
SITE_ID = "bilibili"

POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular?ps=20&pn=1"
RANKING_URL = "https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"

IMG_KEY = "7cd084941338484aae1ad9425b84077c"
SUB_KEY = "4932caff0ff746eab6f01bf08b70ac3e"
EXPECTED_MIXIN_KEY = "ea1db124af3c7062474693fa704f4ff8"


@pytest.fixture
def modules():
    connector = load_plugin(SITES_ROOT, SITE_ID)["connector"]
    common = importlib.import_module(f"{connector.__package__}._common")
    common.reset_caches()
    yield connector, common
    common.reset_caches()


def _task(action: str = "poll_popular", target_url: str = POPULAR_URL, params: dict | None = None):
    if params is None:
        params = {"board": "popular"}
    return SimpleNamespace(
        site_id=SITE_ID,
        task_id="test-task-bili",
        action=action,
        target_url=target_url,
        params=params,
    )


def _nav_body() -> dict:
    return {
        "code": 0,
        "data": {
            "wbi_img": {
                "img_url": f"https://i0.hdslb.com/bfs/wbi/{IMG_KEY}.png",
                "sub_url": f"https://i0.hdslb.com/bfs/wbi/{SUB_KEY}.png",
            }
        },
    }


def _spi_body(buvid3: str = "buvid3-test-001") -> dict:
    return {"code": 0, "data": {"b_3": buvid3, "b_4": "buvid4-test"}}


def _video_item(
    bvid: str,
    *,
    title: str = "测试视频",
    view: int = 123456,
    tname: str = "科技",
    rcmd: str | None = "宝藏UP主",
) -> dict:
    item = {
        "bvid": bvid,
        "aid": 10001,
        "title": title,
        "tname": tname,
        "duration": 321,
        "pubdate": 1735000000,
        "pic": "http://i0.hdslb.com/bfs/archive/cover.jpg",
        "owner": {"name": "UP主", "mid": 42},
        "stat": {
            "view": view,
            "danmaku": 789,
            "reply": 321,
            "favorite": 234,
            "coin": 567,
            "share": 89,
            "like": 4567,
        },
    }
    if rcmd is not None:
        item["rcmd_reason"] = {"content": rcmd, "reason_type": 1}
    return item


def _add_common_fakes(fake: FakeHTTPTransport, buvid3: str = "buvid3-test-001") -> None:
    fake.add(NAV_URL, FakeResponse(_nav_body()), content_type="application/json")
    fake.add(SPI_URL, FakeResponse(_spi_body(buvid3)), content_type="application/json")


def test_wbi_sign_deterministic_sort_and_filter(modules):
    _, common = modules
    params = {"z": 1, "foo": "114!*'()", "bar": "test"}
    original = dict(params)

    signed1 = common.wbi_sign(params, EXPECTED_MIXIN_KEY, wts=1700000000)
    signed2 = common.wbi_sign(params, EXPECTED_MIXIN_KEY, wts=1700000000)

    assert signed1 == signed2
    assert list(signed1.keys()) == ["bar", "foo", "wts", "z", "w_rid"]
    assert signed1["bar"] == "test"
    assert signed1["foo"] == "114"
    assert str(signed1["wts"]) == "1700000000"
    assert signed1["w_rid"] == "8533f9a3e551e09f9c459c7bb1e98487"
    assert len(signed1["w_rid"]) == 32

    signed3 = common.wbi_sign(params, EXPECTED_MIXIN_KEY, wts=1700000001)
    assert signed3["w_rid"] != signed1["w_rid"]
    assert params == original


def test_wbi_fetch_and_buvid3_cached_and_signed_request(modules):
    _, common = modules
    fake = FakeHTTPTransport()
    _add_common_fakes(fake)
    target_url = "https://api.bilibili.com/x/web-interface/search/type"
    fake.add(target_url, {"code": 0, "data": {"result": []}}, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)

    key1 = common.get_mixin_key(ctx)
    key2 = common.get_mixin_key(ctx)
    assert key1 == key2 == EXPECTED_MIXIN_KEY
    assert common.get_buvid3(ctx) == "buvid3-test-001"
    assert common.get_buvid3(ctx) == "buvid3-test-001"

    payload = common.fetch_bili_json(ctx, target_url, params={"keyword": "a!b*c", "page": 1})
    assert payload["code"] == 0

    nav_calls = [c for c in fake.calls if c["url"] == NAV_URL]
    spi_calls = [c for c in fake.calls if c["url"] == SPI_URL]
    target_calls = [c for c in fake.calls if c["url"] == target_url]
    assert len(nav_calls) == 1
    assert len(spi_calls) == 1
    assert len(target_calls) == 1

    call = target_calls[0]
    assert call["impersonate"] == "chrome"
    assert call["cookies"] == {"buvid3": "buvid3-test-001"}
    assert call["params"]["keyword"] == "abc"
    assert "w_rid" in call["params"] and "wts" in call["params"]
    assert call["headers"]["Referer"] == "https://www.bilibili.com/"
    assert call["headers"]["Origin"] == "https://www.bilibili.com"
    assert "zh-CN" in call["headers"]["Accept-Language"]
    assert "Mozilla/5.0" in call["headers"]["User-Agent"]
    for c in fake.calls:
        assert c["impersonate"] == "chrome"


def test_buvid3_graceful_fallback_when_spi_fails(modules):
    connector, common = modules
    fake = FakeHTTPTransport()
    fake.add(SPI_URL, b"upstream error", status_code=502, content_type="text/plain")
    fake.add(POPULAR_URL, {"code": 0, "data": {"list": [_video_item("BV1Fallback")]}}, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)

    assert common.get_buvid3(ctx) is None
    result = connector.run(_task(), ctx)
    assert len(result.records) == 1
    pop_call = [c for c in fake.calls if c["url"] == POPULAR_URL][0]
    assert not (pop_call["cookies"] or {}).get("buvid3")


def test_poll_popular_dedup_missing_fields_and_artifact(modules):
    connector, _ = modules
    full = _video_item("BV1Full", rcmd="科技")
    sparse = {
        "bvid": "BV2Sparse",
        "title": "缺字段视频",
        # no stat / owner / tname / rcmd_reason
    }
    duplicate = _video_item("BV1Full", title="重复条目", view=999, rcmd="另一个")
    body = {"code": 0, "data": {"list": [full, sparse, duplicate, {"title": "无bvid"}]}}

    fake = FakeHTTPTransport()
    _add_common_fakes(fake)
    fake.add(POPULAR_URL, body, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)

    result = connector.run(_task(), ctx)

    assert len(result.records) == 2
    assert len(result.artifacts) == 1
    art = result.artifacts[0]
    assert result.records[0].artifact_id == art.artifact_id

    r1, r2 = result.records
    assert r1.entity_key == "bili:bv:BV1Full"
    assert r2.entity_key == "bili:bv:BV2Sparse"
    assert r1.schema_id == "ranking.item" and r1.schema_version == "1.0"
    assert len(r1.content_hash) == 64

    d1 = r1.data
    assert d1["board"] == "popular"
    assert d1["rank"] == 1
    assert d1["title"] == "测试视频"
    assert d1["url"] == "https://www.bilibili.com/video/BV1Full/"
    assert d1["metric_name"] == "view"
    assert d1["metric_value"] == 123456
    assert d1["summary"] == "UP: UP主 | 播放 123456 · 弹幕 789 · 点赞 4567 · 科技"
    assert d1["tags"] == ["科技"]  # tname 与 rcmd_reason.content 去重
    for key in ("bvid", "aid", "owner_name", "owner_mid", "tname", "duration", "pubdate", "pic", "rcmd_reason", "stat"):
        assert key in d1["extra"]
    for key in ("view", "danmaku", "reply", "favorite", "coin", "share", "like"):
        assert key in d1["extra"]["stat"]
    assert d1["extra"]["owner_name"] == "UP主"
    assert d1["extra"]["owner_mid"] == 42

    d2 = r2.data
    assert d2["rank"] == 2
    assert d2["metric_value"] == 0
    assert d2["tags"] == []
    assert "播放 0 · 弹幕 0 · 点赞 0" in d2["summary"]
    assert all(v == 0 for v in d2["extra"]["stat"].values())
    assert d2["extra"]["rcmd_reason"] is None

    for call in fake.calls:
        assert call["impersonate"] == "chrome"
    pop_calls = [c for c in fake.calls if c["url"] == POPULAR_URL]
    assert pop_calls[0]["cookies"]["buvid3"] == "buvid3-test-001"
    assert all(v == "" for v in pop_calls[0]["proxies"].values())


def test_poll_ranking_fields(modules):
    connector, _ = modules
    fake = FakeHTTPTransport()
    _add_common_fakes(fake)
    fake.add(RANKING_URL, {"code": 0, "data": {"list": [_video_item("BVRank1", view=777)]}}, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)

    task = _task(action="poll_ranking", target_url=RANKING_URL, params={"board": "ranking_all"})
    result = connector.run(task, ctx)
    assert len(result.records) == 1
    data = result.records[0].data
    assert data["board"] == "ranking_all"
    assert data["rank"] == 1
    assert data["metric_value"] == 777
    assert result.records[0].entity_key == "bili:bv:BVRank1"


def test_nonzero_api_code_raises_clear_error(modules):
    connector, _ = modules
    fake = FakeHTTPTransport()
    _add_common_fakes(fake)
    fake.add(POPULAR_URL, {"code": -352, "message": "请求被风控拦截", "data": None}, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)

    with pytest.raises(RuntimeError, match="-352") as exc_info:
        connector.run(_task(), ctx)
    assert "风控" in str(exc_info.value)


def test_capability_gating_and_unknown_action(modules):
    connector, _ = modules
    fake = FakeHTTPTransport()
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser
    with pytest.raises(ValueError, match="unsupported action"):
        connector.run(_task(action="poll_unknown"), ctx)


def test_run_watch_once_diff_artifacts_and_impersonate(tmp_path: Path):
    payload_v1 = {"code": 0, "data": {"list": [_video_item("BVWatch1", view=90), _video_item("BVWatch2", view=80)]}}
    payload_v2 = {"code": 0, "data": {"list": [_video_item("BVWatch1", view=95), _video_item("BVWatch2", view=80)]}}

    fake = FakeHTTPTransport()
    _add_common_fakes(fake)
    fake.add(POPULAR_URL, payload_v1, content_type="application/json")
    r1 = run_watch_once(SITE_ID, tmp_path=tmp_path, sites_dir=SITES_ROOT, transport=fake)
    assert r1.succeeded and r1.diff_count == 2 and len(r1.records) == 2
    assert r1.artifact_paths and r1.artifact_paths[0].is_file()
    assert b"BVWatch1" in r1.artifact_paths[0].read_bytes()
    pop_calls = [c for c in fake.calls if c["url"] == POPULAR_URL]
    assert pop_calls and all(c["impersonate"] == "chrome" for c in pop_calls)

    fake.add(POPULAR_URL, payload_v1, content_type="application/json")
    r2 = run_watch_once(SITE_ID, tmp_path=tmp_path, sites_dir=SITES_ROOT, transport=fake)
    assert r2.succeeded and r2.diff_count == 0 and r2.records == [] and r2.graph_tasks == []

    fake.add(POPULAR_URL, payload_v2, content_type="application/json")
    r3 = run_watch_once(SITE_ID, tmp_path=tmp_path, sites_dir=SITES_ROOT, transport=fake)
    assert r3.succeeded and r3.diff_count == 1 and r3.graph_tasks == []
    assert r3.records[0].entity_key == "bili:bv:BVWatch1"

    payload_v3 = {"code": 0, "data": {"list": [_video_item("BVWatch1", view=99), _video_item("BVWatch2", view=80)]}}
    fake.add(POPULAR_URL, payload_v3, content_type="application/json")
    r4 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        params={"board": "popular", "fetch_details": True},
        transport=fake,
    )
    assert r4.succeeded and r4.diff_count == 1 and len(r4.graph_tasks) == 1


def test_site_modules_pass_ast_audit():
    from tests.architecture._linter import scan_file

    for name in ("connector.py", "rank.py", "_common.py"):
        assert scan_file(SITE_DIR / name) == []
