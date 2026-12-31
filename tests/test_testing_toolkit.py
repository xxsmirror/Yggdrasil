"""Offline unit tests for the official ``yggdrasil.testing`` toolkit."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from yggdrasil.contracts.errors import CapabilityNotDeclaredError
from yggdrasil.testing import FakeHTTPTransport, FakeResponse, make_test_context, run_watch_once

_CONNECTOR = '''"""Impersonated poll with raw snapshot + stable-hash records."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record


def run(task, ctx):
    resp = ctx.http.get(task.target_url, impersonate="chrome")
    art = ctx.artifact_writer(
        resp.content, source_url=resp.url, content_type="application/json", http_status=resp.status_code
    )
    payload = json.loads(resp.content.decode("utf-8"))
    records = []
    for item in payload.get("items", []):
        data = {"title": item["title"], "value": item["value"], "url": resp.url}
        records.append(Record(
            record_id=f"{task.site_id}:{item['id']}:{hashlib.sha256(json.dumps(data).encode()).hexdigest()[:12]}",
            site_id=task.site_id,
            task_id=task.task_id,
            artifact_id=art.artifact_id,
            schema_id="demo.rank",
            schema_version="1.0",
            entity_key=f"item:{item['id']}",
            content_hash=hashlib.sha256(json.dumps(data).encode()).hexdigest(),
            data=data,
            extracted_at=datetime.now(UTC),
        ))
    return PluginResult(artifacts=[art], records=records)
'''


def _site_files(root: Path, site_id: str = "demo_testkit") -> Path:
    base = root / site_id
    base.mkdir(parents=True, exist_ok=True)
    manifest = {
        "site_id": site_id,
        "name": "Demo Testkit",
        "version": "1.0",
        "mode": "full",
        "proxy_mode": "direct",
        "fetch_details": True,
        "workers": ["watch"],
        "capabilities": ["http", "artifact_writer"],
        "external_bins": [],
        "rate_limit": {"requests_per_minute": 2, "max_concurrency": 1},
        "default_sinks": ["json"],
        "export": {
            "entry_worker": "watch",
            "entry_action": "poll",
            "default_sink": "json",
            "extra_assets": [],
        },
        "schedules": [
            {
                "action": "poll",
                "worker": "watch",
                "interval_seconds": 600,
                "target_url": "https://api.demo.test/rank",
            }
        ],
    }
    (base / "manifest.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    (base / "connector.py").write_text(_CONNECTOR, encoding="utf-8")
    return base


def test_fake_response_and_transport_serve_both_httpx_and_impersonate() -> None:
    fake = FakeHTTPTransport()
    fake.add("https://api.test/plain", {"hello": "world"})
    fake.add("https://api.test/chrome", "<html>chrome</html>", content_type="text/html")
    fake.queue("https://api.test/chrome", "<html>chrome-2</html>", content_type="text/html")

    ctx = make_test_context(
        "target_paginated_api",
        sites_dir=Path(__file__).resolve().parents[1] / "sites",
        transport=fake,
    )
    plain = ctx.http.get("https://api.test/plain")
    import json

    assert plain.status_code == 200 and json.loads(plain.content) == {"hello": "world"}
    assert plain.content_type == "application/json"

    c1 = ctx.http.get("https://api.test/chrome", impersonate="chrome")
    c2 = ctx.http.get("https://api.test/chrome", impersonate="chrome")
    assert c1.content.decode() == "<html>chrome</html>"
    assert c2.content.decode() == "<html>chrome-2</html>"

    # Call log records impersonate and URL across both paths.
    assert [c["url"] for c in fake.calls] == [
        "https://api.test/plain", "https://api.test/chrome", "https://api.test/chrome",
    ]
    assert [c["impersonate"] for c in fake.calls] == [None, "chrome", "chrome"]
    assert len(list(FakeResponse("abcdef").iter_content(2))) == 3


def test_make_test_context_preserves_gating_and_in_memory_writer(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _site_files(sites)
    ctx = make_test_context("demo_testkit", sites_dir=sites, transport=FakeHTTPTransport())
    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser

    art = ctx.artifact_writer(b"raw-bytes", content_type="text/html")
    assert art.byte_size == len(b"raw-bytes")
    assert art.content_hash == hashlib.sha256(b"raw-bytes").hexdigest()


def test_run_watch_once_diff_rounds_impersonate_and_snapshots(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _site_files(sites)
    fake = FakeHTTPTransport()
    url = "https://api.demo.test/rank"
    work = tmp_path / "watch_state"

    fake.add(url, {"items": [{"id": "a", "title": "A", "value": 1}, {"id": "b", "title": "B", "value": 2}]})
    r1 = run_watch_once("demo_testkit", tmp_path=work, sites_dir=sites, transport=fake)
    assert r1.succeeded and r1.task.status == "succeeded"
    assert len(r1.records) == 2 and r1.diff_count == 2 and r1.graph_tasks == []
    assert len(r1.artifact_paths) == 1 and r1.artifact_paths[0].is_file()
    assert fake.calls[0]["impersonate"] == "chrome"
    assert fake.calls[0]["proxies"] == {"http": "", "https": "", "all": ""}

    # Round 2 — unchanged content -> 0 diffs, 0 new records, 0 derived graph tasks.
    fake.add(url, {"items": [{"id": "a", "title": "A", "value": 1}, {"id": "b", "title": "B", "value": 2}]})
    r2 = run_watch_once("demo_testkit", tmp_path=work, sites_dir=sites, transport=fake)
    assert r2.succeeded and r2.records == [] and r2.diff_count == 0 and r2.graph_tasks == []
    assert len(r2.all_records) == 2

    # Round 3 — one item changed -> exactly 1 diff + 1 derived graph task.
    fake.add(url, {"items": [{"id": "a", "title": "A", "value": 99}, {"id": "b", "title": "B", "value": 2}]})
    r3 = run_watch_once("demo_testkit", tmp_path=work, sites_dir=sites, transport=fake)
    assert r3.succeeded and len(r3.records) == 1 and r3.diff_count == 1
    assert len(r3.graph_tasks) == 1
    assert all(p.read_bytes() for p in r3.artifact_paths)


def test_make_test_context_injects_explicit_noop_sleeper(tmp_path: Path) -> None:
    import time

    from yggdrasil.runtime.plugin_loader import load_manifest

    sites = tmp_path / "sites"
    _site_files(sites)
    manifest = load_manifest(sites, "demo_testkit")
    manifest = manifest.model_copy(
        update={"capabilities": [*manifest.capabilities, "retry"]}
    )

    fake = FakeHTTPTransport()
    url = "https://api.demo.test/flaky"
    fake.add(url, "busy", status_code=503)
    fake.add(url, {"ok": True})
    ctx = make_test_context(manifest, sites_dir=sites, transport=fake)
    client = ctx.http
    assert client._retry_policy._sleeper is not time.sleep

    t0 = time.perf_counter()
    resp = client.get(url)
    assert resp.status_code == 200 and len(fake.calls) == 2
    assert time.perf_counter() - t0 < 1.0
    assert ctx.retry["policy"]._sleeper is not time.sleep
