"""Offline tests for Steam ranking plugin."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from yggdrasil.contracts.errors import CapabilityNotDeclaredError
from yggdrasil.runtime.plugin_loader import load_plugin
from yggdrasil.testing import FakeHTTPTransport, FakeResponse, make_test_context, run_watch_once

SITES_ROOT = Path(__file__).resolve().parents[2]
SITE_ID = "steam"
URL = "https://store.steampowered.com/api/featuredcategories/?cc=CN&l=schinese"


def _payload(board: str, items: list[dict]) -> bytes:
    return json.dumps({board: {"items": items}}, ensure_ascii=False).encode("utf-8")


def _sample_items() -> list[dict]:
    return [
        {
            "id": 730,
            "name": "Counter-Strike 2",
            "currency": "CNY",
            "final_price": 0,
            "original_price": 0,
            "discount_percent": 0,
            "discounted": False,
            "free": True,
            "windows_available": True,
            "mac_available": False,
            "linux_available": True,
            "header_image": "https://cdn.steam/730/header.jpg",
            "large_capsule_image": "https://cdn.steam/730/large.jpg",
        },
        {
            "id": 1245620,
            "name": "ELDEN RING",
            "currency": "CNY",
            "final_price": 19800,
            "original_price": 29800,
            "discount_percent": 33,
            "discounted": True,
            "windows_available": True,
            "mac_available": False,
            "linux_available": False,
            "header_image": "https://cdn.steam/1245620/header.jpg",
            "large_capsule_image": "https://cdn.steam/1245620/large.jpg",
        },
        # Duplicate app id 1245620: must be skipped, first occurrence kept.
        {
            "id": 1245620,
            "name": "DUPLICATE SHOULD NOT WIN",
            "currency": "CNY",
            "final_price": 100,
            "original_price": 29800,
            "discount_percent": 99,
        },
        {
            "id": 1145360,
            "name": "Hades",
            "currency": "CNY",
            "final_price": 9000,
            "original_price": 9000,
            "discount_percent": 0,
            "discounted": False,
            "windows_available": True,
            "mac_available": True,
            "linux_available": False,
        },
    ]


def _task(action: str, board: str) -> SimpleNamespace:
    return SimpleNamespace(
        site_id=SITE_ID,
        task_id="test-task-1",
        action=action,
        target_url=URL,
        params={"board": board},
    )


def test_poll_top_sellers_fields_dedup_and_artifact() -> None:
    body = _payload("top_sellers", _sample_items())
    fake = FakeHTTPTransport()
    fake.add(URL, FakeResponse(body, content_type="application/json"))
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)

    plugin = load_plugin(SITES_ROOT, SITE_ID)
    result = plugin["connector"].run(_task("poll_top_sellers", "top_sellers"), ctx)

    assert len(result.artifacts) == 1
    art = result.artifacts[0]
    assert art.content_hash == hashlib.sha256(body).hexdigest()
    assert art.byte_size == len(body)
    assert art.content_type == "application/json"

    assert [r.entity_key for r in result.records] == [
        "steam:app:730",
        "steam:app:1245620",
        "steam:app:1145360",
    ]
    for r in result.records:
        assert r.site_id == SITE_ID
        assert r.schema_id == "ranking.item"
        assert r.schema_version == "1.0"
        assert len(r.content_hash) == 64
        assert r.artifact_id == art.artifact_id
        assert r.data["board"] == "top_sellers"
        assert r.data["metric_name"] == "price_cny"

    free, discounted, full_price = [r.data for r in result.records]
    assert (free["rank"], free["metric_value"], free["summary"]) == (1, 0.0, "免费开玩")
    assert free["url"] == "https://store.steampowered.com/app/730/"
    assert free["tags"] == ["Windows", "Linux"]
    assert free["extra"] == {
        "appid": 730,
        "currency": "CNY",
        "original_price_cny": 0.0,
        "discount_percent": 0,
        "header_image": "https://cdn.steam/730/header.jpg",
        "large_capsule_image": "https://cdn.steam/730/large.jpg",
    }

    assert discounted["rank"] == 2
    assert discounted["title"] == "ELDEN RING"
    assert discounted["metric_value"] == 198.0
    assert discounted["summary"] == "¥198.00 (-33%, 原价 ¥298.00)"
    assert discounted["tags"] == ["Windows", "打折"]
    assert discounted["extra"]["original_price_cny"] == 298.0
    assert discounted["extra"]["discount_percent"] == 33

    assert (full_price["rank"], full_price["metric_value"], full_price["summary"]) == (
        3,
        90.0,
        "¥90.00",
    )
    assert full_price["tags"] == ["Windows", "macOS"]


def test_poll_specials_router_and_capability_gate() -> None:
    items = [
        {
            "id": 42,
            "name": "Special Game",
            "currency": "CNY",
            "final_price": 5000,
            "original_price": 10000,
            "discount_percent": 50,
            "discounted": True,
            "windows_available": True,
        }
    ]
    body = _payload("specials", items)
    fake = FakeHTTPTransport()
    fake.add(URL, body, content_type="application/json")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)

    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser

    plugin = load_plugin(SITES_ROOT, SITE_ID)
    result = plugin["connector"].run(_task("poll_specials", "specials"), ctx)
    assert len(result.records) == 1
    assert result.records[0].entity_key == "steam:app:42"
    assert result.records[0].data["board"] == "specials"
    assert result.records[0].data["metric_value"] == 50.0
    assert result.records[0].data["summary"] == "¥50.00 (-50%, 原价 ¥100.00)"

    with pytest.raises(ValueError, match="unsupported action"):
        plugin["connector"].run(_task("unknown_action", "specials"), ctx)


def test_run_watch_once_diff_and_raw_json_artifact(tmp_path: Path) -> None:
    items = _sample_items()[:2]
    body1 = _payload("top_sellers", items)
    fake = FakeHTTPTransport()
    fake.add(URL, body1, content_type="application/json")

    r1 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_top_sellers",
        target_url=URL,
        params={"board": "top_sellers"},
        transport=fake,
    )
    assert r1.succeeded and r1.diff_count == 2 and len(r1.records) == 2
    assert r1.artifact_paths and r1.artifact_paths[0].read_bytes() == body1

    fake.add(URL, body1, content_type="application/json")
    r2 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_top_sellers",
        target_url=URL,
        params={"board": "top_sellers"},
        transport=fake,
    )
    assert r2.succeeded and r2.diff_count == 0 and r2.records == [] and r2.graph_tasks == []

    changed = dict(items[1], final_price=14900, discount_percent=50)
    body3 = _payload("top_sellers", [items[0], changed])
    fake.add(URL, body3, content_type="application/json")
    r3 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_top_sellers",
        target_url=URL,
        params={"board": "top_sellers"},
        transport=fake,
    )
    assert r3.succeeded and r3.diff_count == 1 and r3.graph_tasks == []

    changed2 = dict(items[1], final_price=13900, discount_percent=60)
    body4 = _payload("top_sellers", [items[0], changed2])
    fake.add(URL, body4, content_type="application/json")
    r4 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_top_sellers",
        target_url=URL,
        params={"board": "top_sellers", "fetch_details": True},
        transport=fake,
    )
    assert r4.succeeded and r4.diff_count == 1 and len(r4.graph_tasks) == 1

    specials_body = _payload("specials", items)
    fake.add(URL, specials_body, content_type="application/json")
    r5 = run_watch_once(
        SITE_ID,
        tmp_path=tmp_path,
        sites_dir=SITES_ROOT,
        action="poll_specials",
        target_url=URL,
        params={"board": "specials"},
        transport=fake,
    )
    assert r5.succeeded and r5.diff_count == 2
    assert all(r.data["board"] == "specials" for r in r5.records)
