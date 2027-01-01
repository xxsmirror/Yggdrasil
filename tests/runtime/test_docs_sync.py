"""Tests for Slice 10A documentation self-sync engine and anti-drift guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
import yaml
from typer.testing import CliRunner

from yggdrasil.runtime.cli import app
from yggdrasil.runtime.docs_sync import (
    AUTOGEN_NOTICE,
    render_cli_reference,
    render_sites_catalog,
    sync_documents,
)
from yggdrasil.storage.policy import StoragePolicy

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = REPO_ROOT / "docs"
SITES_DIR = REPO_ROOT / "sites"


def _write_manifest(sites_dir: Path, site_id: str, **overrides: Any) -> Path:
    """Create an isolated site manifest under a temporary sites directory."""
    data: dict[str, Any] = {
        "site_id": site_id,
        "name": site_id,
        "version": "1.0",
        "mode": "full",
        "proxy_mode": "direct",
        "workers": ["watch"],
        "capabilities": ["http", "rate_limit", "retry"],
        "external_bins": [],
        "rate_limit": {"requests_per_minute": 12, "max_concurrency": 1},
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
                "interval_seconds": 3600,
            }
        ],
    }
    for key, value in overrides.items():
        data[key] = value
    site_dir = sites_dir / site_id
    site_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = site_dir / "manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return manifest_path


def test_repo_docs_are_not_stale() -> None:
    """Anti-drift guard: committed docs must match current code facts."""
    items = sync_documents(docs_dir=DOCS_DIR, sites_dir=SITES_DIR, check=True)
    stale = [str(item.path.relative_to(REPO_ROOT)) for item in items if item.changed]
    assert stale == [], (
        f"文档与代码事实不同步（{stale}），请运行 `ygg docs sync` 后重新提交。"
    )


def test_architecture_map_budget_and_sections() -> None:
    """ARCHITECTURE_MAP.md must stay <= 150 lines and cover the 4 core blocks."""
    text = (DOCS_DIR / "ARCHITECTURE_MAP.md").read_text(encoding="utf-8")
    line_count = len(text.splitlines())
    assert line_count <= 150, f"ARCHITECTURE_MAP.md 行数 {line_count} 超过 150 行红线"
    for needle in (
        "## 1. 顶层目录职责与物理隔离红线",
        "## 2. 完整端到端数据流",
        "## 3. 关键架构决策与反直觉避坑录",
        "## 4. 项目文档导航表",
        "entity_latest",
        "proxy_mode: direct",
        "pyarrow",
        "ArtifactStore",
        "非完整自然日",
        "docs/PLUGIN_API.md",
        "docs/LAKE_CONTRACT.md",
        "docs/MIGRATION.md",
        "docs/CLI_REFERENCE.md",
        "docs/SITES_CATALOG.md",
        "HANDOFF.md",
    ):
        assert needle in text, f"ARCHITECTURE_MAP.md 缺少关键内容: {needle}"


def test_cli_docs_sync_and_check_flow(tmp_path: Path) -> None:
    """`ygg docs sync` writes files, `--check` detects drift without writing."""
    runner = CliRunner()
    mini_sites = tmp_path / "sites"
    docs_dir = tmp_path / "docs"
    data_dir = tmp_path / "data"
    _write_manifest(mini_sites, "demo_site")

    base_args = [
        "--data-dir",
        str(data_dir),
        "--sites-dir",
        str(mini_sites),
        "docs",
        "sync",
        "--docs-dir",
        str(docs_dir),
    ]

    # 1. Default mode writes both generated documents.
    res = runner.invoke(app, base_args)
    assert res.exit_code == 0, res.output
    cli_doc = docs_dir / "CLI_REFERENCE.md"
    sites_doc = docs_dir / "SITES_CATALOG.md"
    assert cli_doc.is_file() and sites_doc.is_file()
    cli_text = cli_doc.read_text(encoding="utf-8")
    assert AUTOGEN_NOTICE in cli_text
    assert "`ygg docs sync`" in cli_text and "`--check`" in cli_text
    assert "`ygg storage archive`" in cli_text and "`--older-than-days`" in cli_text

    sites_text = sites_doc.read_text(encoding="utf-8")
    assert AUTOGEN_NOTICE in sites_text
    assert "`demo_site`" in sites_text and "`direct`" in sites_text
    assert "| 12 |" in sites_text and "`poll`（watch）" in sites_text and "3600s" in sites_text
    demo_row = next(line for line in sites_text.splitlines() if line.startswith("| `demo_site` |"))
    assert "| `default` | `snapshot` |" in demo_row
    for policy_name in ("daily_lossless", "high_freq_decay", "text_archive"):
        assert policy_name in sites_text

    # 2. Immediate --check passes (exit code 0) and reports up to date.
    res = runner.invoke(app, base_args + ["--check"])
    assert res.exit_code == 0, res.output
    assert "up to date" in res.output

    # 3. Mutating a manifest makes --check fail (non-zero) without overwriting disk.
    _write_manifest(mini_sites, "demo_site", rate_limit={"requests_per_minute": 99, "max_concurrency": 1})
    before = sites_doc.read_bytes()
    res = runner.invoke(app, base_args + ["--check"])
    assert res.exit_code != 0
    assert "ygg docs sync" in res.output and "stale" in res.output
    assert sites_doc.read_bytes() == before, "--check 模式绝不能写文件"

    # Also deleting a site file (adding another site) is caught by --check.
    _write_manifest(mini_sites, "second_site", proxy_mode="inherit")
    res = runner.invoke(app, base_args + ["--check"])
    assert res.exit_code != 0

    # 4. Re-running default sync refreshes content and check passes again.
    res = runner.invoke(app, base_args)
    assert res.exit_code == 0, res.output
    assert "updated" in res.output
    refreshed = sites_doc.read_text(encoding="utf-8")
    assert "| 99 |" in refreshed and "`second_site`" in refreshed and "`inherit`" in refreshed
    res = runner.invoke(app, base_args + ["--check"])
    assert res.exit_code == 0, res.output


def test_render_cli_reference_reflects_custom_commands() -> None:
    """Reflection lists subcommands, arguments, options, defaults and help text."""
    demo = typer.Typer(help="Demo root.")

    sub = typer.Typer(help="Tools group.")
    demo.add_typer(sub, name="tools")

    @sub.command("run-job")
    def _run_job(
        target: str = typer.Argument(..., help="Target name."),
        limit: int = typer.Option(7, "--limit", "-l", help="Max items."),
        verbose: bool = typer.Option(False, "--verbose", help="Verbose output."),
    ) -> None:
        """Run one demo job."""

    text = render_cli_reference(demo)
    assert "`ygg tools run-job`" in text
    assert "Run one demo job." in text
    assert "`target`" in text and "Target name." in text
    assert "`--limit`, `-l`" in text and "`7`" in text and "Max items." in text
    assert "`--verbose`" in text and "Verbose output." in text


def test_sync_documents_cli_drift_only_marks_cli_file(tmp_path: Path) -> None:
    """CLI-only changes mark CLI_REFERENCE.md stale, not SITES_CATALOG.md."""
    mini_sites = tmp_path / "sites"
    docs_dir = tmp_path / "docs"
    _write_manifest(mini_sites, "only_site")

    demo = typer.Typer()

    @demo.command("first")
    def _first() -> None:
        """First command."""

    sync_documents(docs_dir=docs_dir, sites_dir=mini_sites, app=demo, check=False)
    assert all(not i.changed for i in sync_documents(docs_dir=docs_dir, sites_dir=mini_sites, app=demo, check=True))

    @demo.command("second")
    def _second() -> None:
        """Second command."""

    items = sync_documents(docs_dir=docs_dir, sites_dir=mini_sites, app=demo, check=True)
    by_name = {i.path.name: i.changed for i in items}
    assert by_name == {"CLI_REFERENCE.md": True, "SITES_CATALOG.md": False}
    assert "`ygg second`" in render_cli_reference(demo)


def test_render_sites_catalog_reads_policy_object(tmp_path: Path) -> None:
    """Storage lifecycle summary is derived from policy.py data, not hand-written."""
    _write_manifest(tmp_path, "site_a", proxy_mode="inherit", schedules=[])
    custom = StoragePolicy(normal_artifact_ttl_days=7, event_ttl_days=11, succeeded_task_ttl_days=3)
    text = render_sites_catalog(tmp_path, policy=custom)
    assert "`site_a`" in text and "`inherit`" in text
    assert "normal_artifact_ttl_days = 7" in text
    assert "event_ttl_days = 11" in text
    assert "succeeded_task_ttl_days = 3" in text
    # Site without schedules shows '-' placeholders in action/period cells.
    row = next(line for line in text.splitlines() if line.startswith("| `site_a` |"))
    assert "| `default` | `snapshot` |" in row
    assert row.endswith("| - | - |")


def test_windows_scripts_present_and_valid() -> None:
    """Both PowerShell scripts exist with UTF-8 BOM and expected command steps."""
    scripts_dir = REPO_ROOT / "scripts"
    collect = (scripts_dir / "run_daily_collect.ps1").read_bytes()
    install = (scripts_dir / "install_scheduled_task.ps1").read_bytes()
    assert collect.startswith(b"\xef\xbb\xbf") and install.startswith(b"\xef\xbb\xbf")
    c_text = collect.decode("utf-8-sig")
    for needle in ("Yggdrasil", ".env", "YGG_HTTP_PROXY", "未配置代理", "schedule", "watch", "daily.log", "Maintenance", "archive", "gc"):
        assert needle in c_text
    assert "http://127.0.0.1:7897" not in c_text
    i_text = install.decode("utf-8-sig")
    for needle in ("12:00", "-Time", "Uninstall", "Register-ScheduledTask", "run_daily_collect.ps1"):
        assert needle in i_text
