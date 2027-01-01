"""Offline CLI tests via Typer's CliRunner (zero real network)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from yggdrasil.runtime.cli import app
from yggdrasil.storage.record_store import RecordStore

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


def test_enqueue_payload_json_and_run_site_filter(tmp_path: Path) -> None:
    """``enqueue --payload-json`` persists params and ``run --site`` isolates claims."""
    sites = tmp_path / "sites"
    for site_name in ("alpha_site", "beta_site"):
        site = sites / site_name
        site.mkdir(parents=True)
        (site / "manifest.yaml").write_text(
            f"site_id: {site_name}\nname: {site_name}\nversion: '1.0'\nmode: full\n"
            "workers: [graph]\ncapabilities: [http]\nexternal_bins: []\nrate_limit:\n"
            "  requests_per_minute: 30\n  max_concurrency: 2\ndefault_sinks: [json]\n"
            "export:\n  entry_worker: graph\n  entry_action: crawl\n"
            "  default_sink: json\n  extra_assets: []\n",
            encoding="utf-8",
        )
        (site / "connector.py").write_text(
            "from datetime import UTC, datetime\n"
            "from yggdrasil.contracts.plugin import PluginResult\n"
            "from yggdrasil.contracts.record import Record\n"
            "def run(task, ctx):\n"
            "    data = {'limit': task.params.get('limit')}\n"
            "    now = datetime.now(UTC)\n"
            "    return PluginResult(records=[Record(\n"
            "        record_id='r-'+task.site_id, site_id=task.site_id,\n"
            "        task_id=task.task_id, artifact_id=None, schema_id='demo.item',\n"
            "        schema_version='1.0', entity_key='e-'+task.site_id,\n"
            "        content_hash='0'*64, data=data, extracted_at=now,\n"
            "    )])\n",
            encoding="utf-8",
        )
    data_dir = tmp_path / "data"
    runner = CliRunner()
    for site_name in ("alpha_site", "beta_site"):
        r = runner.invoke(
            app,
            [
                "--data-dir", str(data_dir), "--sites-dir", str(sites),
                "enqueue", site_name, "--worker", "graph", "--action", "crawl",
                "--payload-json", '{"limit": 3}',
            ],
        )
        assert r.exit_code == 0, r.output

    bad = runner.invoke(
        app,
        [
            "--data-dir", str(data_dir), "--sites-dir", str(sites),
            "enqueue", "alpha_site", "--worker", "graph", "--action", "crawl",
            "--payload-json", "[1, 2]",
        ],
    )
    assert bad.exit_code == 1

    r_alpha = runner.invoke(
        app,
        [
            "--data-dir", str(data_dir), "--sites-dir", str(sites),
            "run", "--worker", "graph", "--site", "alpha_site", "--max-tasks", "10",
        ],
    )
    assert r_alpha.exit_code == 0, r_alpha.output
    assert "processed=1" in r_alpha.output

    store = RecordStore(data_dir / "records.db")
    try:
        alpha = store.list_by_site("alpha_site", limit=10)
        beta = store.list_by_site("beta_site", limit=10)
        assert len(alpha) == 1 and alpha[0].data["limit"] == 3
        assert beta == []
    finally:
        store.close()

    r_beta = runner.invoke(
        app,
        [
            "--data-dir", str(data_dir), "--sites-dir", str(sites),
            "run", "--worker", "graph", "--site", "beta_site", "--max-tasks", "10",
        ],
    )
    assert r_beta.exit_code == 0, r_beta.output
    assert "processed=1" in r_beta.output


def test_help_and_readonly_commands_never_create_data_dir(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    sites.mkdir()
    runner = CliRunner()
    data_dir = tmp_path / "never_created_data"

    invocations = [
        ["--data-dir", str(data_dir), "--help"],
        ["--data-dir", str(data_dir), "--sites-dir", str(sites), "site", "list"],
        ["--data-dir", str(data_dir), "--sites-dir", str(sites), "status"],
        [
            "--data-dir", str(data_dir), "--sites-dir", str(sites),
            "tasks", "purge", "--status", "pending",
        ],
        [
            "--data-dir", str(data_dir), "--sites-dir", str(sites),
            "docs", "sync", "--check", "--docs-dir", str(tmp_path / "docs"),
        ],
    ]
    for args in invocations:
        runner.invoke(app, args)
        assert not data_dir.exists(), f"command created data_dir: {args}"
