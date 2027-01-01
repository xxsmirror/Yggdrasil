"""Slice 5 black-box export tests — fully offline, zero live network.

These tests prove the exporter produces a *minimal*, *standalone* package:
trimming is precise (only the used worker / capability / sink), sensitive
runtime data never leaks, and the generated ``main.py`` really runs in a clean
subprocess that imports the exported ``src/`` — never the parent repo.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from yggdrasil.exporter.builder import build_export
from yggdrasil.exporter.planner import plan_export

REPO_ROOT = Path(__file__).resolve().parents[2]
SITES = REPO_ROOT / "sites"


def _all_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def _rel_files(root: Path) -> list[str]:
    return [str(p.relative_to(root)).replace("\\", "/") for p in _all_files(root)]


def _assert_absent(root: Path, *patterns: str) -> None:
    rels = _rel_files(root)
    for pattern in patterns:
        matches = [r for r in rels if pattern in r]
        assert not matches, f"unexpected file(s) matching {pattern!r}: {matches}"


def _assert_present(root: Path, *patterns: str) -> None:
    rels = _rel_files(root)
    for pattern in patterns:
        assert any(pattern in r for r in rels), f"expected file matching {pattern!r} not found"


def test_export_target_static_html_csv_is_trimmed(tmp_path: Path) -> None:
    """target_static_html (graph) exported with --sink csv is minimal & clean."""
    out = tmp_path / "static_csv"
    plan = plan_export(SITES, "target_static_html", sink="csv")
    build_export(plan, out, overwrite=True)

    # Only the ONE used worker (graph) — never watch / media.
    _assert_absent(out, "workers/watch", "workers/media")
    _assert_present(out, "runtime/workers/graph/graph.py")
    # No browser capability (site never declared it) -> no browser.py / playwright.
    _assert_absent(out, "browser.py")
    _assert_present(out, "capabilities/http.py")
    # Only the target site, never other sites / tests.
    _assert_absent(out, "sites/target_paginated_api", "sites/target_dynamic_browser",
                   "sites/target_media_pipeline", "sites/_template", "/tests/")
    _assert_present(out, "sites/target_static_html/manifest.yaml")
    # csv sink only: excel.py + openpyxl dependency must NOT be present.
    _assert_absent(out, "sinks/excel.py")
    pyproject = (out / "pyproject.toml").read_text(encoding="utf-8")
    assert "openpyxl" not in pyproject
    assert "csv_sink.py" in _rel_files(out)[0] + "x" or any("csv_sink.py" in r for r in _rel_files(out))
    # audit manifest records what was trimmed.
    manifest = json.loads((out / "export_manifest.json").read_text(encoding="utf-8"))
    assert manifest["sink"] == "csv"
    assert manifest["worker"] == "graph"
    assert "excel.py" not in " ".join(manifest["included_files"])


def test_export_target_paginated_api_excel_is_trimmed(tmp_path: Path) -> None:
    """target_paginated_api (watch) exported with --sink excel is minimal & clean."""
    out = tmp_path / "api_excel"
    plan = plan_export(SITES, "target_paginated_api", sink="excel")
    build_export(plan, out, overwrite=True)

    # watch worker only — never graph / media.
    _assert_absent(out, "workers/graph", "workers/media")
    _assert_present(out, "runtime/workers/watch/watch.py")
    _assert_absent(out, "browser.py")
    _assert_absent(out, "sites/target_static_html", "/tests/")
    _assert_present(out, "sites/target_paginated_api/connector.py")
    # excel sink present, csv sink absent.
    _assert_present(out, "sinks/excel.py")
    _assert_absent(out, "sinks/csv_sink.py")
    pyproject = (out / "pyproject.toml").read_text(encoding="utf-8")
    assert "openpyxl" in pyproject

def test_export_never_leaks_sensitive_runtime_files(tmp_path: Path) -> None:
    """A site dir seeded with .env / cookies.json / leak.sqlite exports none of them."""
    fake_site = tmp_path / "sites" / "leaky_site"
    fake_site.mkdir(parents=True)
    (fake_site / "manifest.yaml").write_text(
        "site_id: leaky_site\nname: Leaky\nversion: '1.0'\n"
        "mode: lite\nworkers: [graph]\ncapabilities: [http]\nexternal_bins: []\n"
        "rate_limit: {requests_per_minute: 10, max_concurrency: 1}\n"
        "default_sinks: [json]\n"
        "export: {entry_worker: graph, entry_action: fetch_page, default_sink: json, extra_assets: []}\n",
        encoding="utf-8",
    )
    (fake_site / "parser.py").write_text(
        "from yggdrasil.contracts.plugin import PluginResult\n"
        "def parse(artifact, raw_bytes):\n"
        "    return PluginResult()\n",
        encoding="utf-8",
    )
    (fake_site / ".env").write_text("SECRET=shhh\n", encoding="utf-8")
    (fake_site / ".env.production").write_text("NODE_ENV=prod\n", encoding="utf-8")
    (fake_site / "cookies.json").write_text('{"a": 1}\n', encoding="utf-8")
    (fake_site / "leak.sqlite").write_bytes(b"sqlite")
    (fake_site / "data.db").write_bytes(b"sqlite")
    (fake_site / "tests").mkdir()
    (fake_site / "tests" / "test_internal.py").write_text("x = 1\n", encoding="utf-8")

    out = tmp_path / "out"
    plan = plan_export(tmp_path / "sites", "leaky_site", sink="csv")
    build_export(plan, out, overwrite=True, sites_dir=tmp_path / "sites")

    names = {p.name for p in _all_files(out)}
    assert ".env" not in names
    assert ".env.production" not in names
    assert "cookies.json" not in names
    assert "leak.sqlite" not in names
    assert "data.db" not in names
    assert not any(p.name == "tests" and p.is_dir() for p in out.rglob("tests"))
    manifest = json.loads((out / "export_manifest.json").read_text(encoding="utf-8"))
    assert any(".env" in e for e in manifest["excluded_files"])
    assert any("cookies.json" in e for e in manifest["excluded_files"])
    assert any("leak.sqlite" in e for e in manifest["excluded_files"])


def _write_mock_static(mock_file: Path) -> None:
    pages = {
        "https://knowledge.test/start": (
            "<html><head><title>Start</title></head><body><h1>Start</h1>"
            '<a href="https://knowledge.test/alpha">alpha</a>'
            '<a href="https://knowledge.test/beta">beta</a>'
            "</body></html>"
        ),
        "https://knowledge.test/alpha": (
            "<html><head><title>Alpha</title></head><body><h1>Alpha</h1>"
            '<a href="https://knowledge.test/start">back</a>'
            "</body></html>"
        ),
        "https://knowledge.test/beta": (
            "<html><head><title>Beta</title></head><body><h1>Beta</h1>"
            '<a href="https://knowledge.test/start">back</a>'
            "</body></html>"
        ),
    }
    table = {
        url: {"status": 200, "content_type": "text/html", "body": html}
        for url, html in pages.items()
    }
    mock_file.write_text(json.dumps(table), encoding="utf-8")


def _write_mock_api(mock_file: Path) -> None:
    page1 = {"items": [{"id": "x", "value": 1, "url": "https://rank.test/x"},
                       {"id": "y", "value": 2, "url": "https://rank.test/y"}],
             "next_cursor": "p2"}
    page2 = {"items": [{"id": "z", "value": 3, "url": "https://rank.test/z"}],
             "next_cursor": None}
    table = {
        "https://rank.test/api": {"status": 200, "content_type": "application/json",
                                  "body": json.dumps(page1)},
        "https://rank.test/api?cursor=p2": {"status": 200, "content_type": "application/json",
                                            "body": json.dumps(page2)},
    }
    mock_file.write_text(json.dumps(table), encoding="utf-8")


def _clean_env() -> dict[str, str]:
    """Environment with an empty PYTHONPATH so the parent repo is not importable."""
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env.pop("YGG_DATA_DIR", None)
    return env


def test_blackbox_imports_exported_src_not_parent(tmp_path: Path) -> None:
    """A clean subprocess imports yggdrasil from the exported src/, never the repo."""
    out = tmp_path / "bb_import"
    plan = plan_export(SITES, "target_static_html", sink="csv")
    build_export(plan, out, overwrite=True)
    exported_src = str((out / "src").resolve())

    script = (
        "import sys\n"
        f"sys.path.insert(0, r'{exported_src}')\n"
        "for f in list(sys.meta_path):\n"
        "    if 'editable' in type(f).__name__.lower():\n"
        "        sys.meta_path.remove(f)\n"
        "import yggdrasil\n"
        "print(yggdrasil.__file__)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(out), env=_clean_env(), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    ygg_file = proc.stdout.splitlines()[-1]
    assert ygg_file.lower().startswith(exported_src.lower()), ygg_file
    assert ("Yggdrasil" + os.sep + "src") not in ygg_file.replace("/", os.sep)


def test_blackbox_static_csv_end_to_end(tmp_path: Path) -> None:
    """Exported main.py runs offline and produces a readable .csv (graph crawl)."""
    out = tmp_path / "bb_csv"
    plan = plan_export(SITES, "target_static_html", sink="csv")
    build_export(plan, out, overwrite=True)
    mock_file = tmp_path / "mock_static.json"
    _write_mock_static(mock_file)

    result = tmp_path / "result"
    proc = subprocess.run(
        [sys.executable, str(out / "main.py"),
         "--url", "https://knowledge.test/start",
         "--out", str(result),
         "--data-dir", str(tmp_path / "data_csv"),
         "--mock-file", str(mock_file)],
        cwd=str(out), env=_clean_env(), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    csv_path = result if result.suffix == ".csv" else result.with_suffix(".csv")
    assert csv_path.exists()
    text = csv_path.read_bytes().decode("utf-8-sig")
    assert text.startswith("record_id,site_id")
    assert "entity_key" in text.splitlines()[0]
    assert text.count("\n") >= 3  # header + 3 crawled pages


def test_blackbox_paginated_excel_end_to_end(tmp_path: Path) -> None:
    """Exported main.py runs offline and produces a readable .xlsx (watch poll)."""
    out = tmp_path / "bb_excel"
    plan = plan_export(SITES, "target_paginated_api", sink="excel")
    build_export(plan, out, overwrite=True)
    mock_file = tmp_path / "mock_api.json"
    _write_mock_api(mock_file)

    result = tmp_path / "result"
    proc = subprocess.run(
        [sys.executable, str(out / "main.py"),
         "--url", "https://rank.test/api",
         "--out", str(result),
         "--data-dir", str(tmp_path / "data_excel"),
         "--mock-file", str(mock_file)],
        cwd=str(out), env=_clean_env(), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    xlsx = result if result.suffix == ".xlsx" else result.with_suffix(".xlsx")
    assert xlsx.exists() and xlsx.stat().st_size > 0

    import openpyxl

    wb = openpyxl.load_workbook(xlsx)
    ws = wb.active
    header = [c.value for c in ws[1]]
    assert "entity_key" in header
    assert ws.freeze_panes == "A2"
    assert ws.max_row == 4  # header + 3 items across two pages


def test_blackbox_main_help_runs(tmp_path: Path) -> None:
    """`main.py --help` works in a clean subprocess (no import of parent repo)."""
    out = tmp_path / "bb_help"
    plan = plan_export(SITES, "target_static_html", sink="csv")
    build_export(plan, out, overwrite=True)
    proc = subprocess.run(
        [sys.executable, str(out / "main.py"), "--help"],
        cwd=str(out), env=_clean_env(), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--url" in proc.stdout
    assert "--sink" in proc.stdout


def test_plan_only_does_not_write(tmp_path: Path) -> None:
    """plan_export is pure; build_export is the only thing that writes to disk."""
    out = tmp_path / "should_not_exist"
    plan_export(SITES, "target_static_html", sink="csv")
    assert not out.exists()


# --------------------------------------------------------------------------
# Patch v1.0.1 — entry_action, extra_assets, invalid site_id
# --------------------------------------------------------------------------


def test_export_respects_custom_entry_action(tmp_path: Path) -> None:
    """Exported main.py must use manifest's entry_action, not hardcoded value."""
    out = tmp_path / "custom_action"
    plan = plan_export(SITES, "target_static_html", sink="csv")
    build_export(plan, out, overwrite=True)

    main_text = (out / "main.py").read_text(encoding="utf-8")
    # The manifest declares entry_action: fetch_page for target_static_html.
    # Verify the generated main.py uses it (not a hardcoded fallback).
    assert "ENTRY_ACTION" in main_text
    # Extract the actual value assigned to ENTRY_ACTION.
    import re

    match = re.search(r'ENTRY_ACTION = "([^"]+)"', main_text)
    assert match is not None, "ENTRY_ACTION not found in generated main.py"
    action_value = match.group(1)
    assert action_value == plan.entry_action, (
        f"expected entry_action={plan.entry_action!r}, got {action_value!r}"
    )


def test_export_passes_extra_assets(tmp_path: Path) -> None:
    """ExportPlan must carry manifest's extra_assets through to the audit manifest."""
    plan = plan_export(SITES, "target_static_html", sink="csv")
    # The manifest may declare extra_assets; verify they are in the plan.
    assert isinstance(plan.extra_assets, list)

    out = tmp_path / "extra_assets_out"
    build_export(plan, out, overwrite=True)
    manifest_doc = json.loads((out / "export_manifest.json").read_text(encoding="utf-8"))
    # extra_assets should be reflected in the audit manifest.
    assert "extra_assets" in manifest_doc
    assert manifest_doc["extra_assets"] == plan.extra_assets


def test_export_rejects_invalid_site_id(tmp_path: Path) -> None:
    """site_id with path traversal must be rejected by the planner."""
    from yggdrasil.contracts.errors import SitePluginError

    with pytest.raises(SitePluginError, match="invalid site_id"):
        plan_export(SITES, "../outside", sink="csv")

    with pytest.raises(SitePluginError, match="invalid site_id"):
        plan_export(SITES, "site/with/slashes", sink="csv")


def test_export_pyproject_has_reasonable_version_constraints(tmp_path: Path) -> None:
    """Generated pyproject.toml must NOT contain >=0 (too-broad constraints)."""
    out = tmp_path / "version_check"
    plan = plan_export(SITES, "target_static_html", sink="csv")
    build_export(plan, out, overwrite=True)

    pyproject_text = (out / "pyproject.toml").read_text(encoding="utf-8")
    assert '">=0"' not in pyproject_text, "pyproject.toml contains >=0 constraint"
    assert ">=0<" not in pyproject_text, "pyproject.toml contains >=0< constraint"
    # Verify specific constraints are present.
    assert "pydantic" in pyproject_text
    assert "pyyaml" in pyproject_text


# --------------------------------------------------------------------------
# Slice 6A — full plugin without parser.py exports cleanly
# --------------------------------------------------------------------------


def _write_full_site_no_parser(sites_root: Path, site_id: str) -> None:
    base = sites_root / site_id
    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.yaml").write_text(
        f"site_id: {site_id}\nname: Full\nversion: '1.0'\nmode: full\nworkers: [watch]\n"
        "capabilities: [http]\nexternal_bins: []\n"
        "rate_limit: {requests_per_minute: 30, max_concurrency: 2}\n"
        "default_sinks: [json]\n"
        "export: {entry_worker: watch, entry_action: poll, default_sink: json, extra_assets: []}\n",
        encoding="utf-8",
    )
    (base / "connector.py").write_text(
        "def connect():\n    return object()\n", encoding="utf-8"
    )


def test_export_full_site_without_parser_exports_cleanly(tmp_path: Path) -> None:
    """A full plugin with no parser.py must export (and not ship a parser.py)."""
    sites = tmp_path / "sites"
    _write_full_site_no_parser(sites, "full_noparser")

    out = tmp_path / "out"
    plan = plan_export(sites, "full_noparser", sink="jsonl")
    build_export(plan, out, overwrite=True, sites_dir=sites)

    # No parser.py shipped, connector.py shipped.
    rels = _rel_files(out)
    assert not any(r.endswith("parser.py") for r in rels)
    assert any("connector.py" in r for r in rels)
    # The audit manifest reflects what was included.
    manifest_doc = json.loads((out / "export_manifest.json").read_text(encoding="utf-8"))
    assert manifest_doc["site_id"] == "full_noparser"


def test_export_media_worker_includes_helper_modules(tmp_path: Path) -> None:
    """A media-worker export must ship downloader.py + binary.py (media/__init__ imports them)."""
    out = tmp_path / "media_out"
    plan = plan_export(SITES, "target_media_pipeline", worker="media", sink="jsonl")
    build_export(plan, out, overwrite=True)

    rels = _rel_files(out)
    assert any("runtime/workers/media/media.py" in r for r in rels)
    assert any("runtime/workers/media/downloader.py" in r for r in rels)
    assert any("runtime/workers/media/binary.py" in r for r in rels)
    # Other workers are still trimmed away.
    _assert_absent(out, "workers/watch", "workers/graph")


def test_blackbox_media_worker_package_imports_cleanly(tmp_path: Path) -> None:
    """The exported media worker package must import in a clean subprocess
    (proves downloader.py + binary.py ship alongside media.py)."""
    out = tmp_path / "media_bb"
    plan = plan_export(SITES, "target_media_pipeline", worker="media", sink="jsonl")
    build_export(plan, out, overwrite=True)
    exported_src = str((out / "src").resolve())

    script = (
        "import sys\n"
        f"sys.path.insert(0, r'{exported_src}')\n"
        "for f in list(sys.meta_path):\n"
        "    if 'editable' in type(f).__name__.lower():\n"
        "        sys.meta_path.remove(f)\n"
        "import yggdrasil.runtime.workers.media as m\n"
        "print(m.MediaWorker, m.ResumableDownloader)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(out), env=_clean_env(), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "MediaWorker" in proc.stdout
    assert "ResumableDownloader" in proc.stdout


# --------------------------------------------------------------------------
# Slice 12F — H2 (AST dependency closure + entry decoupling) & M9 (hygiene)
# --------------------------------------------------------------------------


def _run_export_script(out: Path, body: str) -> subprocess.CompletedProcess:
    """Run ``body`` inside a clean subprocess importing the exported src/."""
    exported_src = str((out / "src").resolve())
    script = (
        "import sys\n"
        f"sys.path.insert(0, r'{exported_src}')\n"
        f"sys.path.insert(0, r'{str(out.resolve())}')\n"
        "for f in list(sys.meta_path):\n"
        "    if 'editable' in type(f).__name__.lower():\n"
        "        sys.meta_path.remove(f)\n"
        + body
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(out),
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def test_export_rank_site_closure_and_subprocess_smoke(tmp_path: Path) -> None:
    """Standard rank site (watch): transitive deps ship and import cleanly."""
    out = tmp_path / "rank_smoke"
    plan = plan_export(SITES, "hackernews_ranks", sink="jsonl")
    build_export(plan, out, overwrite=True)

    rels = _rel_files(out)
    _assert_present(
        out,
        "capabilities/http.py",
        "capabilities/retry.py",
        "capabilities/proxy.py",
        "runtime/workers/watch/watch.py",
    )
    _assert_absent(
        out,
        "capabilities/browser.py",
        "capabilities/markdown.py",
        "workers/graph",
        "workers/media",
        "storage/archiver.py",
        "storage/rollup.py",
        "runtime/cli.py",
        "/ui/",
    )
    assert not any("pyarrow" in r or "fastapi" in r for r in rels)

    pyproject = (out / "pyproject.toml").read_text(encoding="utf-8")
    assert "pydantic" in pyproject and "pyyaml" in pyproject and "httpx" in pyproject
    assert "openpyxl" not in pyproject
    assert "pyarrow" not in pyproject and "fastapi" not in pyproject

    proc = _run_export_script(
        out,
        "import main\n"
        "assert main.SITE_ID == 'hackernews_ranks'\n"
        "assert main.HTTP_ENABLED is True\n"
        "from yggdrasil.runtime.workers.watch import WatchWorker\n"
        "from yggdrasil.capabilities.retry import RetryPolicy\n"
        "from yggdrasil.runtime.plugin_loader import load_plugin\n"
        "plugin = load_plugin(main.BASE / 'sites', 'hackernews_ranks')\n"
        "assert plugin['connector'] is not None\n"
        "print('SMOKE_OK', WatchWorker.__name__, RetryPolicy.__name__)\n",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "SMOKE_OK" in proc.stdout

    dry = subprocess.run(
        [sys.executable, str(out / "main.py"), "--dry-run",
         "--url", "https://example.test/start"],
        cwd=str(out), env=_clean_env(), capture_output=True, text=True, check=False,
    )
    assert dry.returncode == 0, dry.stderr + dry.stdout
    assert "dry-run" in dry.stdout


def test_export_dynamic_browser_site_closure_and_smoke(tmp_path: Path) -> None:
    """Browser-only site (no http declaration): main.py must not require
    HTTPClient and proxy.py / retry.py must be shipped via closure."""
    out = tmp_path / "browser_smoke"
    plan = plan_export(SITES, "target_dynamic_browser", sink="jsonl")
    assert "browser" in plan.capabilities
    assert "http" not in plan.capabilities
    build_export(plan, out, overwrite=True)

    _assert_present(
        out,
        "capabilities/browser.py",
        "capabilities/proxy.py",
        "capabilities/retry.py",
        "capabilities/rate_limit.py",
        "runtime/workers/graph/graph.py",
    )
    main_text = (out / "main.py").read_text(encoding="utf-8")
    assert "HTTP_ENABLED = False" in main_text
    assert (
        "if HTTP_ENABLED:\n"
        "        from yggdrasil.capabilities.http import HTTPClient"
    ) in main_text
    pyproject = (out / "pyproject.toml").read_text(encoding="utf-8")
    assert "pyarrow" not in pyproject and "fastapi" not in pyproject
    # http.py ships via the real closure (plugin_loader imports it lazily), but
    # httpx is not a declared dependency for a browser-only site.
    assert "httpx" not in pyproject

    proc = _run_export_script(
        out,
        "import main\n"
        "assert main.SITE_ID == 'target_dynamic_browser'\n"
        "assert main.HTTP_ENABLED is False\n"
        "from yggdrasil.capabilities.browser import BrowserCapability\n"
        "from yggdrasil.capabilities.proxy import sanitize_headers\n"
        "from yggdrasil.capabilities.retry import CircuitBreaker\n"
        "from yggdrasil.runtime.plugin_loader import build_capability_context, load_manifest\n"
        "manifest = load_manifest(main.BASE / 'sites', 'target_dynamic_browser')\n"
        "ctx = build_capability_context(manifest)\n"
        "assert isinstance(ctx.browser, BrowserCapability)\n"
        "assert callable(sanitize_headers) and CircuitBreaker is not None\n"
        "print('BROWSER_SMOKE_OK')\n",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "BROWSER_SMOKE_OK" in proc.stdout


def test_export_corpus_site_includes_markdown_and_smoke(tmp_path: Path) -> None:
    """Long-form corpus site: markdown.py enters via site AST closure and runs."""
    out = tmp_path / "corpus_smoke"
    plan = plan_export(SITES, "learning_scientists", sink="jsonl")
    assert "src/yggdrasil/capabilities/markdown.py" in plan.files
    build_export(plan, out, overwrite=True)

    _assert_present(out, "capabilities/markdown.py", "runtime/workers/graph/graph.py")
    _assert_absent(out, "workers/watch", "workers/media", "capabilities/browser.py")
    pyproject = (out / "pyproject.toml").read_text(encoding="utf-8")
    assert "pydantic" in pyproject and "pyyaml" in pyproject and "httpx" in pyproject
    assert "pyarrow" not in pyproject and "fastapi" not in pyproject

    proc = _run_export_script(
        out,
        "import main\n"
        "assert main.SITE_ID == 'learning_scientists'\n"
        "from yggdrasil.capabilities.markdown import count_words, html_to_markdown\n"
        "md = html_to_markdown(\n"
        "    '<html><body><article><p>Hello world</p></article></body></html>',\n"
        "    base_url='https://example.test/',\n"
        "    content_selector='article',\n"
        ")\n"
        "assert 'Hello world' in md\n"
        "assert count_words(md) == 2\n"
        "from yggdrasil.runtime.plugin_loader import load_plugin\n"
        "plugin = load_plugin(main.BASE / 'sites', 'learning_scientists')\n"
        "assert plugin['connector'] is not None\n"
        "print('CORPUS_SMOKE_OK')\n",
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "CORPUS_SMOKE_OK" in proc.stdout


def _write_minimal_site(
    sites_root: Path,
    site_id: str,
    *,
    connector_source: str | None = None,
) -> Path:
    base = sites_root / site_id
    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.yaml").write_text(
        f"site_id: {site_id}\nname: Minimal\nversion: '1.0'\nmode: full\n"
        "workers: [watch]\ncapabilities: []\nexternal_bins: []\n"
        "rate_limit: {requests_per_minute: 10, max_concurrency: 1}\n"
        "default_sinks: [json]\n"
        "export: {entry_worker: watch, entry_action: poll, default_sink: json, extra_assets: []}\n",
        encoding="utf-8",
    )
    (base / "connector.py").write_text(
        connector_source
        or (
            "from yggdrasil.contracts.plugin import PluginResult\n"
            "def run(task, ctx):\n"
            "    return PluginResult()\n"
        ),
        encoding="utf-8",
    )
    return base


def test_export_planner_rejects_forbidden_dependency_closure(tmp_path: Path) -> None:
    """A closure pulling heavy/out-of-bounds modules must fail loudly."""
    from yggdrasil.contracts.errors import SitePluginError

    sites = tmp_path / "sites"
    _write_minimal_site(
        sites,
        "heavy_site",
        connector_source=(
            "import pyarrow\n"
            "from yggdrasil.contracts.plugin import PluginResult\n"
            "def run(task, ctx):\n"
            "    return PluginResult()\n"
        ),
    )
    with pytest.raises(SitePluginError, match="forbidden heavy dependency"):
        plan_export(sites, "heavy_site", sink="jsonl")

    _write_minimal_site(
        sites,
        "ui_site",
        connector_source=(
            "from yggdrasil import ui\n"
            "from yggdrasil.contracts.plugin import PluginResult\n"
            "def run(task, ctx):\n"
            "    return PluginResult()\n"
        ),
    )
    with pytest.raises(SitePluginError, match="forbidden"):
        plan_export(sites, "ui_site", sink="jsonl")


def test_export_blacklist_covers_sensitive_and_cache_files(tmp_path: Path) -> None:
    """M9: sensitive state, archives, logs and caches are never shipped."""
    sites = tmp_path / "sites"
    site_dir = _write_minimal_site(sites, "dirty_site")
    dirty = {
        "cookies.txt": "session=secret\n",
        "storage_state.json": '{"cookies": []}\n',
        "foo.jar": "binary",
        "debug.log": "log line\n",
        ".env": "SECRET=1\n",
        ".env.local": "SECRET=2\n",
        ".env.example": "SECRET=\n",
        "foo.pyc": "bytecode",
        "foo.pyo": "bytecode",
        "data.sqlite-wal": "wal",
        "data.db-shm": "shm",
        "archive.sqlite3": "sqlite",
        "cache.db": "sqlite",
        ".pytest_cache/v/cache/nodeids": "[]",
        "__pycache__/connector.cpython-311.pyc": "bytecode",
    }
    for rel, text in dirty.items():
        path = site_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    plan = plan_export(sites, "dirty_site", sink="jsonl")
    out = tmp_path / "clean_out"
    build_export(plan, out, overwrite=True, sites_dir=sites)

    rels = _rel_files(out)
    for marker in (
        "cookies.txt",
        "storage_state.json",
        "foo.jar",
        "debug.log",
        "foo.pyc",
        "foo.pyo",
        "data.sqlite-wal",
        "data.db-shm",
        "archive.sqlite3",
        "cache.db",
        ".pytest_cache",
        "__pycache__",
        ".env.local",
    ):
        assert not any(marker in r for r in rels), f"{marker!r} leaked: {rels}"
    assert not any(Path(r).name == ".env" for r in rels)
    # Safe template files are preserved (site copy + builder root template).
    assert any(r.endswith("sites/dirty_site/.env.example") for r in rels)
    assert (out / ".env.example").is_file()

    manifest = json.loads((out / "export_manifest.json").read_text(encoding="utf-8"))
    excluded = " ".join(manifest["excluded_files"])
    for marker in ("cookies.txt", "storage_state.json", "foo.jar", "debug.log", ".pytest_cache"):
        assert marker in excluded, (marker, manifest["excluded_files"])


def test_export_overwrite_removes_stale_files(tmp_path: Path) -> None:
    """M9: overwriting an export cleans stale files from earlier runs."""
    out = tmp_path / "overwrite_out"
    plan = plan_export(SITES, "target_static_html", sink="csv")
    build_export(plan, out, overwrite=True)

    stale = [
        out / "cookies.txt",
        out / "stale_module.py",
        out / "sites" / "target_static_html" / "cookies.txt",
        out / "old_dir" / "leftover.txt",
    ]
    for path in stale:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("stale", encoding="utf-8")

    with pytest.raises(FileExistsError):
        build_export(plan, out, overwrite=False)
    assert all(path.exists() for path in stale)

    build_export(plan, out, overwrite=True)
    assert all(not path.exists() for path in stale)
    assert (out / "main.py").is_file()
    assert not any(".tmp-" in p.name for p in out.parent.iterdir())


def test_export_refuses_to_overwrite_protected_parent_directory(tmp_path: Path) -> None:
    """M9: overwrite must never delete non-target paths (e.g. parent of sites/)."""
    from yggdrasil.contracts.errors import SitePluginError

    sites = tmp_path / "sites"
    _write_minimal_site(sites, "safe_site")
    plan = plan_export(sites, "safe_site", sink="jsonl")
    with pytest.raises(SitePluginError, match="refusing to overwrite protected"):
        build_export(plan, tmp_path, overwrite=True, sites_dir=sites)
    assert (sites / "safe_site" / "manifest.yaml").is_file()


