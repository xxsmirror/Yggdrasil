"""Offline tests for the ``ygg site new`` scaffolding command."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from yggdrasil.runtime.cli import app
from yggdrasil.runtime.plugin_loader import load_plugin

REPO_ROOT = Path(__file__).resolve().parents[2]


def _invoke_new(sites: Path, args: list[str]) -> object:
    runner = CliRunner()
    return runner.invoke(
        app, ["--sites-dir", str(sites), "site", "new", *args]
    )


def test_site_new_lite_generates_loadable_plugin(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    result = _invoke_new(sites, ["mysite", "--mode", "lite", "--worker", "graph"])
    assert result.exit_code == 0, result.output

    base = sites / "mysite"
    assert (base / "manifest.yaml").is_file()
    assert (base / "parser.py").is_file()
    assert not (base / "connector.py").exists()  # lite: no extra parser shell / connector

    plugin = load_plugin(sites, "mysite")
    assert plugin["manifest"].mode == "lite"
    assert plugin["parser"] is not None
    assert plugin["connector"] is None

    generated_test = (base / "tests" / "test_mysite.py").read_text(encoding="utf-8")
    assert "test_lite_has_parser" in generated_test


def test_site_new_full_generates_loadable_plugin(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    result = _invoke_new(sites, ["fullsite", "--mode", "full", "--worker", "media"])
    assert result.exit_code == 0, result.output

    base = sites / "fullsite"
    assert (base / "manifest.yaml").is_file()
    assert (base / "connector.py").is_file()
    # full: connector is the entry point, no throwaway parser shell required
    assert not (base / "parser.py").exists()

    plugin = load_plugin(sites, "fullsite")
    assert plugin["manifest"].mode == "full"
    assert plugin["connector"] is not None
    assert plugin["parser"] is None

    generated_test = (base / "tests" / "test_fullsite.py").read_text(encoding="utf-8")
    assert "test_full_has_no_parser" in generated_test
    assert "test_lite_has_parser" not in generated_test


def test_generated_plugins_pass_ast_boundary(tmp_path: Path) -> None:
    from tests.architecture._linter import scan_source

    sites = tmp_path / "sites"
    _invoke_new(sites, ["liteone", "--mode", "lite"])
    _invoke_new(sites, ["fulltwo", "--mode", "full"])

    for site_id in ("liteone", "fulltwo"):
        base = sites / site_id
        for name in ("parser.py", "connector.py"):
            path = base / name
            if path.is_file():
                source = path.read_text(encoding="utf-8")
                assert scan_source(source, "sites", f"{site_id}/{name}") == []


def test_site_new_rejects_invalid_site_id(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    sites.mkdir()
    result = _invoke_new(sites, ["../bad"])
    assert result.exit_code == 1
    # nothing escaped the sites directory (../bad would resolve to tmp_path/bad)
    assert not (tmp_path / "bad").exists()
    assert [p.name for p in sites.iterdir()] == []


def test_site_new_rejects_invalid_mode(tmp_path: Path) -> None:
    sites = tmp_path / "sites"
    result = _invoke_new(sites, ["x", "--mode", "bogus"])
    assert result.exit_code == 1
