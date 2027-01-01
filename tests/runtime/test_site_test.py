"""Offline unit tests for ``run_site_test`` and ``ygg site test``."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.runtime import site_test as site_test_mod
from yggdrasil.runtime.cli import app
from yggdrasil.runtime.plugin_loader import load_plugin
from yggdrasil.runtime.site_test import resolve_action_target, run_site_test
from yggdrasil.testing import FakeHTTPTransport

NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)

_COMMON = '''"""Shared acquisition helper."""

from __future__ import annotations

from yggdrasil.contracts.plugin import PluginResult


def fetch_board(task, ctx, parse_fn):
    resp = ctx.http.get(task.target_url, impersonate="chrome")
    art = ctx.artifact_writer(
        resp.content, source_url=resp.url, content_type="application/json", http_status=resp.status_code
    )
    rows = parse_fn(resp.content, task)
    return PluginResult(artifacts=[art], records=rows)
'''

_RANK = '''"""Board item parser."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

from yggdrasil.contracts.record import Record


def parse_rows(raw, task):
    items = json.loads(raw.decode("utf-8"))
    out = []
    for rank, item in enumerate(items, start=1):
        data = {"rank": rank, "title": item["title"], "metric_name": "score", "metric_value": item["score"]}
        out.append(Record(
            record_id=uuid.uuid4().hex,
            site_id=task.site_id,
            task_id=task.task_id,
            schema_id="demo.item",
            schema_version="1.0",
            entity_key=f"{task.params.get('board')}:{item['id']}",
            content_hash=hashlib.sha256(json.dumps(data).encode()).hexdigest(),
            data=data,
            extracted_at=datetime.now(UTC),
        ))
    return out
'''

_CONNECTOR = '''"""Thin action router over sibling modules."""

from __future__ import annotations

from ._common import fetch_board
from .rank import parse_rows


def run(task, ctx):
    return fetch_board(task, ctx, parse_rows)
'''


def _write_demo_site(root: Path, site_id: str = "demo_rank", *, with_schedules: bool = True) -> Path:
    base = root / site_id
    base.mkdir(parents=True, exist_ok=True)
    manifest = {
        "site_id": site_id,
        "name": "Demo Rank",
        "version": "1.0",
        "mode": "full",
        "proxy_mode": "direct",
        "workers": ["watch"],
        "capabilities": ["http", "artifact_writer"],
        "external_bins": [],
        "rate_limit": {"requests_per_minute": 6, "max_concurrency": 1},
        "default_sinks": ["json"],
        "export": {
            "entry_worker": "watch",
            "entry_action": "poll_a",
            "default_sink": "json",
            "extra_assets": [],
        },
        "schedules": (
            [
                {
                    "action": "poll_a",
                    "worker": "watch",
                    "interval_seconds": 3600,
                    "target_url": "https://demo.test/a",
                    "params": {"board": "board_a"},
                },
                {
                    "action": "poll_b",
                    "worker": "watch",
                    "interval_seconds": 3600,
                    "target_url": "https://demo.test/b",
                    "params": {"board": "board_b"},
                },
            ]
            if with_schedules
            else []
        ),
    }
    (base / "manifest.yaml").write_text(yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8")
    (base / "connector.py").write_text(_CONNECTOR, encoding="utf-8")
    (base / "rank.py").write_text(_RANK, encoding="utf-8")
    (base / "_common.py").write_text(_COMMON, encoding="utf-8")
    return base


def _fake() -> FakeHTTPTransport:
    fake = FakeHTTPTransport()
    rows_a = [{"id": "1", "title": "Alpha", "score": 9.5}, {"id": "2", "title": "Beta", "score": 8.8}]
    rows_b = [{"id": "3", "title": "Gamma", "score": 7.1}]
    for _ in range(5):
        fake.add("https://demo.test/a", rows_a)
        fake.add("https://demo.test/b", rows_b)
    return fake


def test_multi_file_plugin_relative_imports_load(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _write_demo_site(sites)
    plugin = load_plugin(sites, "demo_rank")
    assert plugin["connector"] is not None and plugin["parser"] is None
    # Two different site dirs with same site_id must not share stale submodules.
    sites2 = tmp_path / "sites2"
    _write_demo_site(sites2)
    (sites2 / "demo_rank" / "rank.py").write_text(
        _RANK.replace("demo.item", "demo.v2.item"), encoding="utf-8"
    )
    plugin2 = load_plugin(sites2, "demo_rank")
    assert plugin2["connector"] is not plugin["connector"]


def test_resolve_action_target_defaults(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _write_demo_site(sites)
    _write_demo_site(sites, "no_sched", with_schedules=False)
    with_s = load_plugin(sites, "demo_rank")["manifest"]
    no_s = load_plugin(sites, "no_sched")["manifest"]

    assert resolve_action_target(with_s) == (
        "poll_a", "https://demo.test/a", {"board": "board_a"}, "watch"
    )
    assert resolve_action_target(with_s, "poll_b")[1:3] == ("https://demo.test/b", {"board": "board_b"})
    assert resolve_action_target(no_s) == ("poll_a", None, {}, "watch")


def test_run_site_test_isolated_and_repeats_without_dedupe(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _write_demo_site(sites)
    data_dir = tmp_path / "official_data"
    fake = _fake()

    r1 = run_site_test(
        "demo_rank",
        sites_dir=sites,
        data_dir=data_dir,
        transport=fake,
        impersonate_transport=fake,
        now=NOW,
        work_dir=tmp_path / "work",
    )
    r2 = run_site_test(
        "demo_rank",
        sites_dir=sites,
        data_dir=data_dir,
        transport=fake,
        impersonate_transport=fake,
        now=NOW,
        work_dir=tmp_path / "work",
    )
    assert r1.ok and r2.ok
    assert r1.action == "poll_a" and r1.worker_type == "watch" and r1.proxy_mode == "direct"
    assert len(r1.records) == 2 and r1.elapsed_seconds >= 0
    assert {r.data["title"] for r in r1.records} == {"Alpha", "Beta"}
    assert len(r1.artifact_paths) == 1 and r1.artifact_paths[0].is_file()
    # Raw snapshot saved on disk inside the isolated run directory (never production).
    work_root = (tmp_path / "work").resolve()
    assert work_root in r1.artifact_paths[0].resolve().parents
    assert fake.calls[0]["impersonate"] == "chrome"
    assert fake.calls[0]["proxies"] == {"http": "", "https": "", "all": ""}

    # Same instant, repeated run: never deduplicated by schedule bucket.
    # Official task / record / event ledgers are never touched or created.
    assert not (data_dir / "tasks.db").exists()
    assert not (data_dir / "records.db").exists()
    assert not (data_dir / "events.db").exists()
    assert not (data_dir / "artifacts").exists()
    assert not (data_dir / "debug").exists()

    rb = run_site_test(
        "demo_rank",
        action="poll_b",
        sites_dir=sites,
        data_dir=data_dir,
        transport=fake,
        impersonate_transport=fake,
        work_dir=tmp_path / "work",
    )
    assert rb.ok and rb.action == "poll_b"
    assert [r.data["title"] for r in rb.records] == ["Gamma"]


def test_ygg_site_test_cli_variants_and_save_debug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sites = tmp_path / "sites"
    _write_demo_site(sites)
    data_dir = tmp_path / "data"
    fake = _fake()

    def fake_client_builder(manifest, **kwargs):
        return HTTPClient(
            proxy_mode=manifest.proxy_mode,
            transport=fake,
            impersonate_transport=fake,
            sleeper=lambda _s: None,
            retry={"max_attempts": 1},
        )

    monkeypatch.setattr(site_test_mod, "_build_site_http_client", fake_client_builder)
    runner = CliRunner()

    res = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--sites-dir", str(sites), "site", "test", "demo_rank", "--save-debug"],
    )
    assert res.exit_code == 0, res.output
    assert "action=poll_a" in res.output and "proxy_mode=direct" in res.output
    assert "records: 2" in res.output
    assert "entity_key=board_a:1" in res.output and "title=Alpha" in res.output
    assert "raw snapshots:" in res.output and "debug report:" in res.output

    debug_line = next(
        line for line in res.output.splitlines() if line.startswith("debug report:")
    )
    debug_file = Path(debug_line.split("debug report:", 1)[1].strip())
    assert debug_file.is_file()
    payload = json.loads(debug_file.read_text(encoding="utf-8"))
    assert payload["record_count"] == 2 and payload["ok"] is True
    # Debug report and snapshots never pollute production data_dir.
    assert not data_dir.exists()

    res_pos = runner.invoke(
        app, ["--data-dir", str(data_dir), "--sites-dir", str(sites), "site", "test", "demo_rank", "poll_b"]
    )
    assert res_pos.exit_code == 0 and "action=poll_b" in res_pos.output and "title=Gamma" in res_pos.output

    res_opt = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--sites-dir", str(sites), "site", "test", "demo_rank", "--action", "poll_b"],
    )
    assert res_opt.exit_code == 0 and "action=poll_b" in res_opt.output
    assert not data_dir.exists()


def test_ygg_site_test_cli_failure_and_unknown_site_exit_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sites = tmp_path / "sites"
    _write_demo_site(sites)
    data_dir = tmp_path / "data"
    empty_fake = FakeHTTPTransport()  # unmatched URLs -> HTTP 404

    def fake_client_builder(manifest, **kwargs):
        return HTTPClient(
            transport=empty_fake,
            impersonate_transport=empty_fake,
            sleeper=lambda _s: None,
            retry={"max_attempts": 1},
        )

    monkeypatch.setattr(site_test_mod, "_build_site_http_client", fake_client_builder)
    runner = CliRunner()
    res = runner.invoke(
        app, ["--data-dir", str(data_dir), "--sites-dir", str(sites), "site", "test", "demo_rank"]
    )
    assert res.exit_code == 1
    assert "site test failed" in res.output
    assert not data_dir.exists()

    missing = runner.invoke(
        app, ["--data-dir", str(data_dir), "--sites-dir", str(sites), "site", "test", "no_such_site"]
    )
    assert missing.exit_code == 1 and "site test error" in missing.output
