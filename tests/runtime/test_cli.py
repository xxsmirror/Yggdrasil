"""Offline CLI tests via Typer's CliRunner (zero real network)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from yggdrasil.runtime.cli import app

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_SITES = REPO_ROOT / "sites"


def test_site_lists_shipped_targets() -> None:
    runner = CliRunner()
    result = runner.invoke(
        app, ["--sites-dir", str(REAL_SITES), "site", "list"]
    )
    assert result.exit_code == 0, result.output
    assert "target_static_html" in result.output
    assert "target_paginated_api" in result.output
    assert "mode=lite" in result.output
    assert "mode=full" in result.output


def test_enqueue_then_status(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    site = sites / "demo"
    site.mkdir(parents=True)
    (site / "manifest.yaml").write_text(
        "site_id: demo\nname: Demo\nversion: '1.0'\nmode: lite\nworkers: [graph]\n"
        "capabilities: [http]\nexternal_bins: []\nrate_limit:\n"
        "  requests_per_minute: 30\n  max_concurrency: 2\ndefault_sinks: [json]\n"
        "export:\n  entry_worker: graph\n  entry_action: fetch_page\n"
        "  default_sink: json\nextra_assets: []\n",
        encoding="utf-8",
    )
    (site / "parser.py").write_text(
        "from yggdrasil.contracts.plugin import PluginResult\n"
        "def parse(artifact, raw_bytes):\n    return PluginResult()\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    runner = CliRunner()
    r1 = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--sites-dir", str(sites),
         "enqueue", "demo", "--worker", "graph", "--action", "fetch_page",
         "--url", "https://demo.test/x", "--priority", "10"],
    )
    assert r1.exit_code == 0, r1.output
    assert "inserted" in r1.output

    r2 = runner.invoke(
        app, ["--data-dir", str(data_dir), "--sites-dir", str(sites), "status"]
    )
    assert r2.exit_code == 0, r2.output
    assert "pending: 1" in r2.output
    assert "total tasks: 1" in r2.output


def test_run_graph_offline(tmp_path: Path) -> None:
    """Run a graph worker against a full-mode connector that needs no network."""
    sites = tmp_path / "sites"
    site = sites / "offline_site"
    site.mkdir(parents=True)
    (site / "manifest.yaml").write_text(
        "site_id: offline_site\nname: Offline\nversion: '1.0'\nmode: full\n"
        "workers: [graph]\ncapabilities: [http]\nexternal_bins: []\nrate_limit:\n"
        "  requests_per_minute: 30\n  max_concurrency: 2\ndefault_sinks: [json]\n"
        "export:\n  entry_worker: graph\n  entry_action: go\n"
        "  default_sink: json\n  extra_assets: []\n",
        encoding="utf-8",
    )
    (site / "parser.py").write_text(
        "from yggdrasil.contracts.plugin import PluginResult\n"
        "def parse(artifact, raw_bytes):\n    return PluginResult()\n",
        encoding="utf-8",
    )
    (site / "connector.py").write_text(
        "from yggdrasil.contracts.plugin import PluginResult\n"
        "def run(task, ctx):\n"
        "    return PluginResult(records=[])\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    runner = CliRunner()

    r1 = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--sites-dir", str(sites),
         "enqueue", "offline_site", "--worker", "graph", "--action", "go"],
    )
    assert r1.exit_code == 0, r1.output

    r2 = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "--sites-dir", str(sites),
         "run", "--worker", "graph", "--once"],
    )
    assert r2.exit_code == 0, r2.output
    assert "processed=1" in r2.output

    r3 = runner.invoke(
        app, ["--data-dir", str(data_dir), "--sites-dir", str(sites), "status"]
    )
    assert r3.exit_code == 0, r3.output
    assert "succeeded: 1" in r3.output
