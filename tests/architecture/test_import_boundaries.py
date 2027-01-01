"""Architecture import-boundary tests (Baseline D — static AST fence).

These tests enforce the dependency matrix in ``docs/rules/10-architecture.md``
using a pure-stdlib AST linter. They MUST run fast (< 2s) and fully offline.
"""

from __future__ import annotations

from pathlib import Path

from tests.architecture._linter import REPO_ROOT, scan_source, scan_tree


def _scan(source: str, layer: str, rel: str = "<string>") -> list:
    return scan_source(source, layer, rel)


def test_real_source_tree_has_no_boundary_violations() -> None:
    """The shipped src/ and sites/ trees must be boundary-clean."""
    violations = scan_tree(REPO_ROOT / "src")
    for v in scan_tree(REPO_ROOT / "sites"):
        if "/tests/" not in v.file:
            violations.append(v)
    assert violations == [], "\n" + "\n".join(str(v) for v in violations)


def test_contracts_may_import_pydantic() -> None:
    assert _scan("import pydantic\nfrom pydantic import BaseModel\n", "contracts") == []


def test_contracts_must_not_import_storage() -> None:
    v = _scan("from yggdrasil.storage import TaskStore\n", "contracts")
    assert len(v) == 1 and "storage" in v[0].message


def test_contracts_must_not_import_runtime() -> None:
    v = _scan("from yggdrasil.runtime import cli\n", "contracts")
    assert len(v) == 1 and "runtime" in v[0].message


def test_sites_may_import_contracts() -> None:
    assert _scan("from yggdrasil.contracts.task import Task\n", "sites") == []


def test_sites_must_not_import_sqlite3() -> None:
    v = _scan("import sqlite3\n", "sites")
    assert len(v) == 1 and "sqlite3" in v[0].message


def test_sites_must_not_import_httpx() -> None:
    v = _scan("import httpx\n", "sites")
    assert len(v) == 1 and "httpx" in v[0].message


def test_sites_must_not_import_urllib_request() -> None:
    v = _scan("from urllib.request import urlopen\n", "sites")
    assert len(v) == 1 and "urllib.request" in v[0].message


def test_sites_may_import_pure_memory_stdlib() -> None:
    """Pure in-memory stdlib (hashing/encoding/parsing) is explicitly allowed."""
    src = (
        "import hashlib\n"
        "import hmac\n"
        "import base64\n"
        "import re\n"
        "import json\n"
        "from urllib.parse import urlparse, parse_qs\n"
    )
    assert _scan(src, "sites") == []


def test_sites_must_not_import_requests() -> None:
    v = _scan("import requests\n", "sites")
    assert len(v) == 1 and "requests" in v[0].message


def test_sites_must_not_import_curl_cffi() -> None:
    v = _scan("from curl_cffi import requests\n", "sites")
    assert len(v) == 1 and "curl_cffi" in v[0].message


def test_sites_must_not_import_subprocess() -> None:
    v = _scan("import subprocess\n", "sites")
    assert len(v) == 1 and "subprocess" in v[0].message


def test_sites_must_not_import_playwright() -> None:
    v = _scan("import playwright\n", "sites")
    assert len(v) == 1 and "playwright" in v[0].message


def test_worker_isolation_watch_must_not_import_graph() -> None:
    v = _scan(
        "from yggdrasil.runtime.workers.graph import GraphWorker\n",
        "runtime",
        rel="src/yggdrasil/runtime/workers/watch/watcher.py",
    )
    assert len(v) == 1 and "graph" in v[0].message


def test_worker_isolation_same_worker_allowed() -> None:
    v = _scan(
        "from yggdrasil.runtime.workers.watch import Watcher\n",
        "runtime",
        rel="src/yggdrasil/runtime/workers/watch/watcher.py",
    )
    assert v == []


def test_runtime_must_not_import_exporter() -> None:
    v = _scan("from yggdrasil.exporter import packager\n", "runtime")
    assert len(v) == 1 and "exporter" in v[0].message


def test_runtime_must_not_statically_import_sites() -> None:
    v = _scan("import sites\n", "runtime")
    assert len(v) == 1 and "sites" in v[0].message


def test_capabilities_http_must_not_import_playwright() -> None:
    v = _scan(
        "import playwright\n",
        "capabilities",
        rel="src/yggdrasil/capabilities/http.py",
    )
    assert len(v) == 1 and "playwright" in v[0].message


def test_template_parser_is_boundary_clean() -> None:
    """The shipped template plugin must pass the linter."""
    path = REPO_ROOT / "sites" / "_template" / "parser.py"
    assert path.is_file()
    assert scan_tree(path.parent) == []


def test_temporary_violating_code_is_caught(tmp_path: Path) -> None:
    """Baseline D negative test: a temporary site file importing forbidden
    dependencies MUST be intercepted precisely by the AST audit."""
    bad = tmp_path / "bad_site.py"
    bad.write_text("import sqlite3\nimport httpx\nfrom urllib.request import urlopen\n", encoding="utf-8")
    violations = _scan(bad.read_text(encoding="utf-8"), "sites", rel="sites/bad_site.py")
    assert len(violations) == 3
    messages = " | ".join(v.message for v in violations)
    assert "sqlite3" in messages
    assert "httpx" in messages
    assert "urllib.request" in messages


def test_site_tests_may_import_yggdrasil_testing() -> None:
    """``sites/<site_id>/tests/*.py`` is a test-only zone allowing testing helpers."""
    src = (
        "from yggdrasil.testing import (\n"
        "    FakeResponse, FakeHTTPTransport, make_test_context, run_watch_once,\n"
        ")\n"
    )
    assert _scan(src, "site_tests", rel="sites/demo/tests/test_demo.py") == []
    real_test = REPO_ROOT / "sites" / "douban_rank" / "tests" / "test_douban_rank.py"
    assert real_test.is_file()
    # Existing site tests import httpx / runtime internals freely without violations.
    from tests.architecture._linter import scan_file

    assert scan_file(real_test) == []


def test_production_and_core_layers_must_not_import_yggdrasil_testing() -> None:
    for layer in ("contracts", "capabilities", "storage", "runtime", "sites"):
        v = _scan(
            "import yggdrasil.testing\nfrom yggdrasil.testing import FakeHTTPTransport\n",
            layer,
            rel=f"src/yggdrasil/{layer}/sample.py" if layer != "sites" else "sites/demo/connector.py",
        )
        assert len(v) == 2, f"{layer} must reject yggdrasil.testing imports: {v}"
        assert all("yggdrasil.testing" in item.message for item in v)


def test_submodule_imports_of_forbidden_packages_are_caught() -> None:
    """Prefix matching closes the ``from yggdrasil.storage.task_store import ...`` loophole."""
    v = _scan(
        "from yggdrasil.storage.task_store import TaskStore\n",
        "sites",
        rel="sites/demo/connector.py",
    )
    assert len(v) == 1


def test_non_ui_layers_must_not_import_yggdrasil_ui() -> None:
    """Core, runtime, exporter and plugins must never import the optional UI package."""
    src = (
        "import yggdrasil.ui\n"
        "from yggdrasil.ui import app\n"
        "from yggdrasil.ui.service import list_sites\n"
    )
    for layer, rel in (
        ("contracts", "src/yggdrasil/contracts/a.py"),
        ("capabilities", "src/yggdrasil/capabilities/http.py"),
        ("storage", "src/yggdrasil/storage/gc.py"),
        ("runtime", "src/yggdrasil/runtime/cli.py"),
        ("exporter", "src/yggdrasil/exporter/planner.py"),
        ("sites", "sites/demo/connector.py"),
    ):
        v = _scan(src, layer, rel=rel)
        assert len(v) == 3, f"{layer} must reject yggdrasil.ui imports: {v}"


def test_non_ui_layers_must_not_import_fastapi_or_starlette() -> None:
    src = "import fastapi\nfrom starlette.responses import HTMLResponse\n"
    for layer in ("contracts", "capabilities", "storage", "runtime", "exporter", "sites"):
        v = _scan(src, layer)
        assert len(v) == 2
        # Even lazy function-scope fastapi imports are forbidden outside yggdrasil.ui.
        v_lazy = _scan("def f():\n    import fastapi\n", layer)
        assert len(v_lazy) == 1


def test_uvicorn_import_boundary() -> None:
    """uvicorn is forbidden in non-ui layers except function-lazy CLI startup in runtime."""
    assert len(_scan("import uvicorn\n", "runtime")) == 1
    assert _scan("def ui():\n    import uvicorn\n", "runtime") == []
    for layer in ("contracts", "capabilities", "storage", "exporter", "sites"):
        assert len(_scan("def f():\n    import uvicorn\n", layer)) == 1


def test_ui_layer_may_import_fastapi_and_reuse_core() -> None:
    src = (
        "import fastapi\n"
        "import uvicorn\n"
        "from yggdrasil.runtime.site_test import run_site_test\n"
        "from yggdrasil.storage.gc import collect_storage_stats\n"
    )
    assert _scan(src, "ui", rel="src/yggdrasil/ui/app.py") == []


# --------------------------------------------------------------------------
# Slice 12F — M15: from-import submodule bypass + dynamic import guard
# --------------------------------------------------------------------------


def test_sites_from_import_submodule_bypass_is_caught() -> None:
    v = _scan("from urllib import request\n", "sites", rel="sites/demo/connector.py")
    assert len(v) == 1 and "urllib.request" in v[0].message

    v = _scan("from http import client\n", "sites", rel="sites/demo/connector.py")
    assert len(v) == 1 and "http.client" in v[0].message

    v = _scan("from yggdrasil import storage\n", "sites", rel="sites/demo/connector.py")
    assert len(v) == 1 and "storage" in v[0].message


def test_sites_dynamic_imports_are_forbidden() -> None:
    for src in (
        'import importlib\nimportlib.import_module("sqlite3")\n',
        '__import__("httpx")\n',
        'import importlib\nimportlib.__import__("requests")\n',
        'from importlib import import_module\nimport_module("playwright")\n',
    ):
        v = _scan(src, "sites", rel="sites/demo/connector.py")
        assert len(v) == 1, (src, v)
        assert "dynamic import" in v[0].message


def test_sites_may_import_markdown_capability() -> None:
    src = (
        "from yggdrasil.capabilities.markdown import html_to_markdown, count_words\n"
        "import yggdrasil.capabilities.markdown as md\n"
    )
    assert _scan(src, "sites", rel="sites/demo/_common.py") == []
    # Every other capability module remains forbidden for site plugins.
    v = _scan(
        "from yggdrasil.capabilities.http import HTTPClient\n",
        "sites",
        rel="sites/demo/connector.py",
    )
    assert len(v) == 1 and "yggdrasil.capabilities.http" in v[0].message


def test_runtime_lazy_ui_importlib_remains_allowed() -> None:
    src = (
        "import importlib\n"
        "def ui():\n"
        '    return importlib.import_module("yggdrasil.ui.app")\n'
    )
    assert _scan(src, "runtime", rel="src/yggdrasil/runtime/cli.py") == []
