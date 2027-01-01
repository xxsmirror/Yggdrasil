"""Static AST import-boundary linter for Yggdrasil.

Implements the dependency matrix defined in ``docs/rules/10-architecture.md``
purely with the standard-library ``ast`` module (no third-party deps), so the
architecture test suite runs fast and fully offline.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Python standard library module names (3.10+).
STDLIB: frozenset[str] = frozenset(sys.stdlib_module_names)

# Third-party + stdlib modules strictly forbidden inside sites/ plugins.
SITES_FORBIDDEN: frozenset[str] = frozenset(
    {
        "httpx",
        "curl_cffi",
        "requests",
        "aiohttp",
        "playwright",
        "selenium",
        "sqlite3",
        "subprocess",
        "urllib.request",
        "http.client",
    }
)

# Pure in-memory capability modules that site plugins may import explicitly
# (e.g. shared Markdown rendering for long-form corpora). Everything else
# under ``yggdrasil.capabilities`` remains forbidden for ``sites``.
SITES_ALLOWED_YGG_MODULES: frozenset[str] = frozenset(
    {"yggdrasil.capabilities.markdown"}
)

# Layers whose isolation must never be bypassed with dynamic imports
# (``importlib.import_module`` / ``__import__``). ``runtime`` keeps its
# documented lazy ``importlib`` CLI loading, and ``site_tests`` may use
# ``importlib.util`` helpers in offline tests.
DYNAMIC_IMPORT_FORBIDDEN_LAYERS: frozenset[str] = frozenset(
    {"contracts", "capabilities", "storage", "exporter", "sites"}
)

# Internal yggdrasil subpackages each layer MUST NOT import.
# ``yggdrasil.testing`` is an offline test-only helper: site tests under
# ``sites/<site_id>/tests/`` (layer ``site_tests``) may import it freely, while
# production code in every other layer must never depend on it.
FORBIDDEN_YGG: dict[str, frozenset[str]] = {
    "contracts": frozenset(
        {
            "yggdrasil.capabilities",
            "yggdrasil.storage",
            "yggdrasil.runtime",
            "yggdrasil.exporter",
            "yggdrasil.testing",
            "yggdrasil.ui",
        }
    ),
    "capabilities": frozenset(
        {
            "yggdrasil.storage",
            "yggdrasil.runtime",
            "yggdrasil.exporter",
            "yggdrasil.testing",
            "yggdrasil.ui",
        }
    ),
    "storage": frozenset(
        {
            "yggdrasil.capabilities",
            "yggdrasil.runtime",
            "yggdrasil.exporter",
            "yggdrasil.testing",
            "yggdrasil.ui",
        }
    ),
    "runtime": frozenset(
        {"yggdrasil.exporter", "yggdrasil.testing", "yggdrasil.ui"}
    ),
    "exporter": frozenset({"yggdrasil.ui"}),
    "sites": frozenset(
        {
            "yggdrasil.capabilities",
            "yggdrasil.storage",
            "yggdrasil.runtime",
            "yggdrasil.exporter",
            "yggdrasil.testing",
            "yggdrasil.ui",
        }
    ),
    "ui": frozenset({"yggdrasil.exporter", "yggdrasil.testing"}),
    "site_tests": frozenset(),
}

# Optional web-console dependencies that must never leak into core/plugin/export layers.
WEB_ONLY_ROOTS: frozenset[str] = frozenset({"fastapi", "starlette"})

WORKERS = frozenset({"watch", "graph", "media"})
WORKER_RE = re.compile(r"src/yggdrasil/runtime/workers/([^/]+)/")


@dataclass(frozen=True)
class Violation:
    """A single import-boundary violation."""

    file: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.message}"


def _layer_for_rel(rel: str) -> str | None:
    """Map a repo-relative path to its architectural layer."""
    if rel.startswith("src/yggdrasil/contracts/"):
        return "contracts"
    if rel.startswith("src/yggdrasil/capabilities/"):
        return "capabilities"
    if rel.startswith("src/yggdrasil/storage/"):
        return "storage"
    if rel.startswith("src/yggdrasil/runtime/"):
        return "runtime"
    if rel.startswith("src/yggdrasil/ui/"):
        return "ui"
    if rel.startswith("src/yggdrasil/exporter/"):
        return "exporter"
    if rel.startswith("sites/") and "/tests/" in rel:
        return "site_tests"
    if rel.startswith("sites/"):
        return "sites"
    return None


def _worker_for_rel(rel: str) -> str | None:
    """Return the worker name for a runtime workers file, if any."""
    m = WORKER_RE.search(rel)
    return m.group(1) if m else None


def _prefixes(target: str) -> list[str]:
    """Return every dotted prefix of ``target`` (``a.b.c`` -> a, a.b, a.b.c)."""
    parts = target.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


def _iter_import_targets(tree: ast.AST) -> list[tuple[str, str, int]]:
    """Return ``(base_module, full_target, lineno)`` for absolute imports.

    ``from urllib import request`` yields both ``urllib`` and the combined
    ``urllib.request`` so submodule-based bypasses cannot evade the audit.
    """
    out: list[tuple[str, str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((alias.name, alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            # Relative imports are intra-package; not a cross-boundary risk.
            if node.level and node.level > 0:
                continue
            base = node.module
            if not base:
                continue
            for alias in node.names:
                full = base if alias.name == "*" else f"{base}.{alias.name}"
                out.append((base, full, node.lineno))
    return out


def _dynamic_import_calls(tree: ast.AST) -> list[tuple[str, int]]:
    """Detect ``importlib.import_module`` / ``__import__`` style calls."""
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in {"__import__", "import_module"}:
            out.append((func.id, node.lineno))
        elif isinstance(func, ast.Attribute) and func.attr in {
            "import_module",
            "__import__",
        }:
            if isinstance(func.value, ast.Name) and func.value.id in {
                "importlib",
                "builtins",
            }:
                out.append((f"{func.value.id}.{func.attr}", node.lineno))
    return out


def scan_source(source: str, layer: str, rel: str = "<string>") -> list[Violation]:
    """Scan source text for import-boundary violations in the given layer."""
    violations: list[Violation] = []
    worker = _worker_for_rel(rel) if layer == "runtime" else None
    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError as exc:
        violations.append(Violation(rel, exc.lineno or 0, f"SyntaxError: {exc.msg}"))
        return violations

    func_spans = [
        (n.lineno, n.end_lineno)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.end_lineno is not None
    ]

    for base, full, lineno in _iter_import_targets(tree):
        # Explicit whitelist: pure in-memory capability modules are allowed
        # for site plugins (shared markdown rendering).
        if layer == "sites" and any(
            full == allowed or full.startswith(f"{allowed}.")
            for allowed in SITES_ALLOWED_YGG_MODULES
        ):
            continue
        candidates: list[str] = []
        for target in (base, full):
            for prefix in _prefixes(target):
                if prefix not in candidates:
                    candidates.append(prefix)
        root = full.split(".")[0]
        in_function = any(start <= lineno <= end for start, end in func_spans)

        # --- Optional local web console isolation ---
        if layer != "ui":
            if root in WEB_ONLY_ROOTS:
                violations.append(
                    Violation(
                        rel,
                        lineno,
                        f"{layer} must not import {full} (only yggdrasil.ui may use it)",
                    )
                )
            elif root == "uvicorn" and (layer != "runtime" or not in_function):
                violations.append(
                    Violation(
                        rel,
                        lineno,
                        f"{layer} must not import {full} outside lazy CLI function scope",
                    )
                )

        # --- Internal yggdrasil imports ---
        if root == "yggdrasil":
            forbidden = FORBIDDEN_YGG.get(layer, frozenset())
            if any(
                candidate == pkg or candidate.startswith(f"{pkg}.")
                for pkg in forbidden
                for candidate in candidates
            ):
                violations.append(
                    Violation(rel, lineno, f"{layer} must not import {full}")
                )
            # runtime MUST NEVER statically import sites.
            if layer == "runtime" and full.startswith("yggdrasil.sites"):
                violations.append(
                    Violation(rel, lineno, "runtime must not statically import sites")
                )
            # Worker isolation: watch/graph/media must not import each other.
            if layer == "runtime" and worker:
                for target in (base, full):
                    if not target.startswith("yggdrasil.runtime.workers."):
                        continue
                    other = target[len("yggdrasil.runtime.workers."):].split(".")[0]
                    if other in WORKERS and other != worker:
                        violations.append(
                            Violation(
                                rel,
                                lineno,
                                f"worker {worker} must not import worker {other}",
                            )
                        )
                        break
            continue

        # --- Top-level sites package import (runtime only) ---
        if layer == "runtime" and root == "sites":
            violations.append(
                Violation(rel, lineno, "runtime must not statically import sites")
            )
            continue

        # --- Standard library ---
        if root in STDLIB:
            if layer == "sites":
                matched = next(
                    (c for c in candidates if c in SITES_FORBIDDEN),
                    None,
                )
                if matched is not None:
                    violations.append(
                        Violation(rel, lineno, f"sites must not import {matched}")
                    )
            continue

        # --- Third-party ---
        if layer == "sites":
            matched = next(
                (
                    c
                    for c in candidates
                    if c in SITES_FORBIDDEN or c.split(".")[0] in SITES_FORBIDDEN
                ),
                None,
            )
            if matched is not None:
                violations.append(
                    Violation(rel, lineno, f"sites must not import {matched}")
                )
        # capabilities.http MUST NOT import playwright (heavy optional dep).
        if (
            layer == "capabilities"
            and "capabilities/http" in rel.replace("\\", "/")
            and root == "playwright"
        ):
            violations.append(
                Violation(rel, lineno, "capabilities.http must not import playwright")
            )

    # --- Dynamic imports would bypass the static boundary audit ---
    if layer in DYNAMIC_IMPORT_FORBIDDEN_LAYERS:
        for call_name, lineno in _dynamic_import_calls(tree):
            violations.append(
                Violation(
                    rel,
                    lineno,
                    f"{layer} must not use dynamic import ({call_name})",
                )
            )

    return violations


def scan_file(path: Path) -> list[Violation]:
    """Scan a single file, deriving its layer from its repo-relative path."""
    rel = path.relative_to(REPO_ROOT).as_posix()
    layer = _layer_for_rel(rel)
    if layer is None:
        return []
    source = path.read_text(encoding="utf-8")
    return scan_source(source, layer, rel)


def scan_tree(root: Path) -> list[Violation]:
    """Recursively scan all ``*.py`` files under ``root``."""
    violations: list[Violation] = []
    for path in sorted(root.rglob("*.py")):
        violations.extend(scan_file(path))
    return violations
