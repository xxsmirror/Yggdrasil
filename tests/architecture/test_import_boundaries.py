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
