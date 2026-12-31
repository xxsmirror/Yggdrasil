"""Offline tests for the stateless scheduler (injectable clock, zero sleep)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from typer.testing import CliRunner

from yggdrasil.runtime.cli import app
from yggdrasil.runtime.scheduler import discover_schedules, tick
from yggdrasil.storage.task_store import TaskStore

T0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


def _write_site(sites: Path, site_id: str, schedules_yaml: str) -> None:
    site = sites / site_id
    site.mkdir(parents=True)
    (site / "manifest.yaml").write_text(
        "\n".join(
            [
                f"site_id: {site_id}",
                f"name: {site_id}",
                'version: "1.0"',
                "mode: lite",
                "workers: [graph]",
                "capabilities: []",
                "external_bins: []",
                "rate_limit:",
                "  requests_per_minute: 30",
                "  max_concurrency: 2",
                "default_sinks: [json]",
                "export:",
                "  entry_worker: graph",
                "  entry_action: poll",
                "  default_sink: json",
                "  extra_assets: []",
                schedules_yaml,
            ]
        ),
        encoding="utf-8",
    )
    (site / "parser.py").write_text(
        "from yggdrasil.contracts.plugin import PluginResult\n"
        "def parse(artifact, raw_bytes):\n    return PluginResult()\n",
        encoding="utf-8",
    )


def test_same_bucket_repeated_tick_deduplicates(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "demo",
        "schedules:\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 60\n"
        "    enabled: true\n",
    )
    store = TaskStore(tmp_path / "tasks.db")
    try:
        first = tick(store, sites, now=T0)
        second = tick(store, sites, now=T0 + timedelta(seconds=30))
        assert len(first) == 1
        assert second == []  # same bucket -> deduplicated
        assert store.count_all() == 1
    finally:
        store.close()


def test_crossing_into_next_bucket_enqueues_new_round(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "demo",
        "schedules:\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 60\n"
        "    enabled: true\n",
    )
    store = TaskStore(tmp_path / "tasks.db")
    try:
        tick(store, sites, now=T0)
        # Still inside bucket bucket(T0) = 0 // 60
        assert tick(store, sites, now=T0 + timedelta(seconds=59)) == []
        # Cross into bucket 1 -> fresh round, different idempotency key
        second = tick(store, sites, now=T0 + timedelta(seconds=60))
        assert len(second) == 1
        assert store.count_all() == 2
    finally:
        store.close()


def test_disabled_schedule_is_skipped(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "demo",
        "schedules:\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 60\n"
        "    enabled: false\n",
    )
    store = TaskStore(tmp_path / "tasks.db")
    try:
        assert tick(store, sites, now=T0) == []
        assert store.count_all() == 0
    finally:
        store.close()


def test_schedule_run_once_cli(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "demo",
        "schedules:\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 60\n"
        "    enabled: true\n",
    )
    data_dir = tmp_path / "data"
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--sites-dir", str(sites), "schedule", "run", "--once"],
    )
    assert result.exit_code == 0, result.output
    assert "dispatched 1 task(s)" in result.output
    store = TaskStore(data_dir / "tasks.db")
    try:
        assert store.count_all() == 1
    finally:
        store.close()


def test_same_action_different_params_worker_interval_do_not_collide(tmp_path: Path) -> None:
    """M11: idempotency key includes worker, interval and normalized params hash."""
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "demo",
        "schedules:\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 60\n"
        "    params: {board: alpha}\n"
        "    enabled: true\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 60\n"
        "    params: {board: beta}\n"
        "    enabled: true\n"
        "  - action: poll\n"
        "    worker: watch\n"
        "    interval_seconds: 60\n"
        "    params: {board: alpha}\n"
        "    enabled: true\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 120\n"
        "    params: {board: alpha}\n"
        "    enabled: true\n",
    )
    store = TaskStore(tmp_path / "tasks.db")
    try:
        dispatched = tick(store, sites, now=T0)
        assert len(dispatched) == 4
        keys = {task.idempotency_key for task in store.list_tasks(limit=10)}
        assert len(keys) == 4
        assert store.count_all() == 4
        # Same tick again is still deduplicated per distinct key.
        assert tick(store, sites, now=T0 + timedelta(seconds=1)) == []
        assert store.count_all() == 4
    finally:
        store.close()


def test_discover_schedules_logs_structured_warning_for_invalid_manifest(
    tmp_path: Path, caplog
) -> None:
    """L3: invalid manifests are skipped but logged with site + error details."""
    sites = tmp_path / "sites"
    _write_site(
        sites,
        "good_site",
        "schedules:\n"
        "  - action: poll\n"
        "    worker: graph\n"
        "    interval_seconds: 60\n"
        "    enabled: true\n",
    )
    bad = sites / "bad_site"
    bad.mkdir(parents=True)
    (bad / "manifest.yaml").write_text(
        "site_id: bad_site\nname: bad\nversion: '1.0'\nmode: bogus_mode\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="yggdrasil.runtime.scheduler"):
        schedules = discover_schedules(sites)
    assert [site_id for site_id, _ in schedules] == ["good_site"]
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert records, "invalid manifest must emit a warning, not be silently swallowed"
    assert any("bad_site" in r.getMessage() for r in records)
    assert any(getattr(r, "site_id", None) == "bad_site" for r in records)
    assert any(getattr(r, "error_type", None) for r in records)
