"""Exporter planner — dependency resolution & minimal-copy planning.

Given a target site plugin, compute the **minimal** set of source files and
third-party dependencies required to build a standalone, client-ready package.

Internal dependencies are resolved with a real **AST import closure** starting
from the export entry modules, the selected worker / sink / declared
capabilities and the site plugin files: every reachable ``yggdrasil.*`` module
is traced recursively so transitive dependencies (``_dispatch -> retry``,
``browser -> proxy``, corpus sites -> ``capabilities.markdown`` ...) are never
missed. A lightweight guard rejects any closure that would drag in forbidden
console / cold-lake modules (``yggdrasil.ui``, ``yggdrasil.exporter``,
``pyarrow`` ...).

The planner never copies the exporter itself, never copies unused workers or
capabilities, and applies a hard security blacklist (per ``40-security.md``)
to the site directory copy.

The output is a pure :class:`ExportPlan` data object; writing it to disk is the
builder's job (:mod:`yggdrasil.exporter.builder`).
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from yggdrasil.contracts.errors import SitePluginError
from yggdrasil.runtime.plugin_loader import load_manifest

REPO_ROOT = Path(__file__).resolve().parents[3]

# Repo-relative source roots the planner reads from.
_SRC = "src/yggdrasil"
_SITES = "sites"

# Files/modules that are ALWAYS part of a standalone package (the minimal core).
_CORE_STORAGE = (
    "storage/__init__.py",
    "storage/task_store.py",
    "storage/artifact_store.py",
    "storage/record_store.py",
    "storage/sinks/__init__.py",
    "storage/sinks/jsonl.py",
    "storage/sinks/markdown.py",
)
_CORE_RUNTIME = (
    "runtime/__init__.py",
    "runtime/plugin_loader.py",
    "runtime/workers/__init__.py",
    "runtime/workers/_dispatch.py",
)

# Capability module file names (relative to capabilities/).
_CAPABILITY_FILES: dict[str, str] = {
    "http": "http.py",
    "browser": "browser.py",
    "proxy": "proxy.py",
    "rate_limit": "rate_limit.py",
    "retry": "retry.py",
    "auth": "auth.py",
    "markdown": "markdown.py",
}

# Files rewritten by the builder (trimmed) — never recurse into the original
# eager package ``__init__`` files or unused workers/sinks would leak in.
_SKIP_CLOSURE_SCAN: frozenset[str] = frozenset(
    {
        f"{_SRC}/storage/sinks/__init__.py",
        f"{_SRC}/runtime/workers/__init__.py",
    }
)

# Import roots that must never appear in a lightweight delivery closure.
_FORBIDDEN_HEAVY_IMPORTS: frozenset[str] = frozenset(
    {
        "pyarrow",
        "fastapi",
        "starlette",
        "uvicorn",
        "yggdrasil.ui",
        "yggdrasil.exporter",
        "yggdrasil.testing",
    }
)

# Internal module files that are out of bounds for a standalone site export.
_FORBIDDEN_CLOSURE_PREFIXES: tuple[str, ...] = (
    "src/yggdrasil/ui/",
    "src/yggdrasil/exporter/",
    "src/yggdrasil/testing.py",
    "src/yggdrasil/runtime/cli.py",
    "src/yggdrasil/runtime/runner.py",
    "src/yggdrasil/runtime/scheduler.py",
    "src/yggdrasil/runtime/site_test.py",
    "src/yggdrasil/runtime/docs_sync.py",
    "src/yggdrasil/storage/archiver.py",
    "src/yggdrasil/storage/rollup.py",
    "src/yggdrasil/storage/gc.py",
    "src/yggdrasil/storage/lock.py",
    "src/yggdrasil/storage/manifest.py",
    "src/yggdrasil/storage/policy.py",
)

# Third-party import root -> distribution name recorded in pyproject.toml.
_IMPORT_DISTRIBUTIONS: dict[str, str] = {
    "pydantic": "pydantic",
    "yaml": "pyyaml",
    "httpx": "httpx",
    "openpyxl": "openpyxl",
    "bs4": "beautifulsoup4",
    "beautifulsoup4": "beautifulsoup4",
}

# Hard security blacklist (40-security.md): never copied into a deliverable.
_BLACKLIST_NAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".git",
        ".ygg_data",
        ".ygg_corpus",
        "cookies.json",
        "cookies.txt",
        "storage_state.json",
    }
)
_BLACKLIST_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo", ".jar", ".log", ".cookies")
_BLACKLIST_DB_RE = re.compile(r"\.(sqlite|db)(?:$|[.\-_0-9])")
_BLACKLIST_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        "tests",
        "logs",
        ".git",
        ".ygg_data",
        ".ygg_corpus",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_ENV_TEMPLATE_NAME = ".env.example"


@dataclass(frozen=True)
class ExportPlan:
    """The minimal set of files + dependencies for a standalone export."""

    site_id: str
    version: str
    worker: str
    sink: str
    capabilities: list[str]
    external_bins: list[str]
    entry_action: str = "poll"
    extra_assets: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    third_party_deps: list[str] = field(default_factory=list)

    @property
    def site_files(self) -> list[str]:
        """Only the files copied from ``sites/<site_id>/``."""
        return [f for f in self.files if f.startswith(f"{_SITES}/")]


def _is_blacklisted(rel: str) -> bool:
    """Return True when a site-relative path must be excluded from the export."""
    parts = rel.split("/")
    for part in parts:
        if part in _BLACKLIST_DIRS or part in _BLACKLIST_NAMES:
            return True
    name = parts[-1]
    if name == _ENV_TEMPLATE_NAME:
        # Keep the safe, secret-free template while excluding real env files.
        return False
    if name in _BLACKLIST_NAMES:
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    for suffix in _BLACKLIST_SUFFIXES:
        if name.endswith(suffix):
            return True
    return bool(_BLACKLIST_DB_RE.search(name))


def _collect_contracts() -> list[str]:
    """Every module under contracts/ (the leaf layer)."""
    base = REPO_ROOT / _SRC / "contracts"
    return [f"{_SRC}/contracts/{p.name}" for p in sorted(base.glob("*.py"))]


class _ImportCollector(ast.NodeVisitor):
    """Collect import edges while skipping guarded (conditional) imports.

    Module-level imports and unconditional function-body imports are hard
    dependencies. Imports nested inside ``if`` / ``try`` / loops (capability
    branches, optional heavy-dependency guards) are intentionally skipped so
    the trimmed package stays precise.
    """

    def __init__(self) -> None:
        self._control_depth = 0
        self._function_depth = 0
        self.internal_targets: list[str] = []
        self.top_level_external: set[str] = set()
        self.all_external: set[str] = set()
        self.all_internal: set[str] = set()

    def _visit_control(self, node: ast.AST) -> None:
        self._control_depth += 1
        self.generic_visit(node)
        self._control_depth -= 1

    def visit_If(self, node: ast.If) -> None:
        self._visit_control(node)

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_control(node)

    def visit_TryStar(self, node: ast.AST) -> None:
        self._visit_control(node)

    def visit_For(self, node: ast.For) -> None:
        self._visit_control(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_control(node)

    def visit_While(self, node: ast.While) -> None:
        self._visit_control(node)

    def visit_With(self, node: ast.With) -> None:
        self._visit_control(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_control(node)

    def visit_Match(self, node: ast.AST) -> None:
        self._visit_control(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function_depth += 1
        self.generic_visit(node)
        self._function_depth -= 1

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function_depth += 1
        self.generic_visit(node)
        self._function_depth -= 1

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._record(alias.name, [])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level and node.level > 0:
            return
        base = node.module
        if not base:
            return
        self._record(base, [alias.name for alias in node.names])

    def _record(self, module: str, aliases: list[str]) -> None:
        root = module.split(".")[0]
        if root == "yggdrasil":
            self.all_internal.add(module)
            for alias in aliases:
                if alias and alias != "*":
                    self.all_internal.add(f"{module}.{alias}")
            if self._control_depth == 0:
                self.internal_targets.append(module)
                for alias in aliases:
                    if alias and alias != "*":
                        self.internal_targets.append(f"{module}.{alias}")
            return
        if root in sys.stdlib_module_names or root == "__future__":
            return
        self.all_external.add(root)
        if self._control_depth == 0 and self._function_depth == 0:
            self.top_level_external.add(root)


def _resolve_module_file(module: str) -> str | None:
    """Map an internal ``yggdrasil.*`` module path to its repo-relative file."""
    if module == "yggdrasil":
        rel = f"{_SRC}/__init__.py"
        return rel if (REPO_ROOT / rel).is_file() else None
    if not module.startswith("yggdrasil."):
        return None
    parts = module.split(".")[1:]
    base = REPO_ROOT / _SRC
    candidate = base.joinpath(*parts).with_suffix(".py")
    if candidate.is_file():
        return f"{_SRC}/{'/'.join(parts)}.py"
    package_init = base.joinpath(*parts) / "__init__.py"
    if package_init.is_file():
        return f"{_SRC}/{'/'.join(parts)}/__init__.py"
    return None


def _source_path_for(rel: str, *, sites_dir: Path) -> Path | None:
    if rel.startswith(f"{_SITES}/"):
        return sites_dir / rel[len(_SITES) + 1:]
    return REPO_ROOT / rel


def _assert_lightweight_closure(
    files: set[str],
    all_external: set[str],
    all_internal: set[str],
) -> None:
    for rel in sorted(files):
        for prefix in _FORBIDDEN_CLOSURE_PREFIXES:
            if rel == prefix or rel.startswith(prefix):
                raise SitePluginError(
                    f"export dependency closure pulled forbidden module file: {rel}"
                )
    for root in sorted(all_external):
        if root in _FORBIDDEN_HEAVY_IMPORTS:
            raise SitePluginError(
                f"export dependency closure pulled forbidden heavy dependency: {root}"
            )
    for module in sorted(all_internal):
        for forbidden in _FORBIDDEN_HEAVY_IMPORTS:
            if module == forbidden or module.startswith(f"{forbidden}."):
                raise SitePluginError(
                    f"export dependency closure pulled forbidden module: {module}"
                )


def _resolve_import_closure(
    seed_files: list[str],
    *,
    sites_dir: Path,
) -> tuple[list[str], set[str]]:
    """Expand seed files into the transitive internal import closure.

    Returns ``(included_files, top_level_external_import_roots)``.
    """
    files: set[str] = set()
    queue: list[str] = []
    top_level_external: set[str] = set()
    all_external: set[str] = set()
    all_internal: set[str] = set()

    def enqueue(rel: str) -> None:
        if rel not in files:
            files.add(rel)
            queue.append(rel)

    for rel in seed_files:
        enqueue(rel)

    while queue:
        rel = queue.pop()
        if rel in _SKIP_CLOSURE_SCAN or not rel.endswith(".py"):
            continue
        path = _source_path_for(rel, sites_dir=sites_dir)
        if path is None or not path.is_file():
            raise SitePluginError(f"planned file missing on disk: {rel}")
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            raise SitePluginError(f"cannot parse {rel}: {exc}") from exc
        collector = _ImportCollector()
        collector.visit(tree)
        top_level_external.update(collector.top_level_external)
        all_external.update(collector.all_external)
        all_internal.update(collector.all_internal)
        for target in collector.internal_targets:
            resolved = _resolve_module_file(target)
            if resolved is not None:
                enqueue(resolved)

    _assert_lightweight_closure(files, all_external, all_internal)
    return sorted(files), top_level_external


def plan_export(
    sites_dir: str | Path,
    site_id: str,
    *,
    sink: str | None = None,
    worker: str | None = None,
) -> ExportPlan:
    """Compute the minimal export plan for ``site_id``.

    Parameters
    ----------
    sink:
        Override the manifest's default sink (``csv`` / ``excel`` /
        ``markdown`` / ``jsonl``). When ``None`` the manifest default is used.
    worker:
        Override the manifest's entry worker (``watch`` / ``graph`` /
        ``media``). When ``None`` the manifest entry worker is used.
    """
    # Validate site_id before any filesystem access.
    if not site_id or ".." in site_id or "/" in site_id or "\\" in site_id:
        raise SitePluginError(
            f"invalid site_id {site_id!r}: must not contain path separators or '..'"
        )
    if not re.match(r"^[a-zA-Z0-9_-]+$", site_id):
        raise SitePluginError(
            f"invalid site_id {site_id!r}: must match [a-zA-Z0-9_-]+"
        )

    sites_dir = Path(sites_dir)
    manifest = load_manifest(sites_dir, site_id)
    site_dir = sites_dir / site_id

    resolved_sink = sink or manifest.export.default_sink
    resolved_worker = worker or manifest.export.entry_worker
    if resolved_worker not in ("watch", "graph", "media"):
        raise SitePluginError(f"unsupported worker for export: {resolved_worker!r}")
    if resolved_sink not in ("csv", "excel", "markdown", "jsonl"):
        raise SitePluginError(f"unsupported sink for export: {resolved_sink!r}")

    caps = list(manifest.capabilities)

    # 1) Seed files: minimal core + the ONE used worker + declared capabilities
    #    + selected sink.
    seeds: list[str] = [f"{_SRC}/__init__.py"]
    seeds.extend(_collect_contracts())
    seeds.extend(f"{_SRC}/{p}" for p in _CORE_STORAGE)
    seeds.extend(f"{_SRC}/{p}" for p in _CORE_RUNTIME)
    seeds.append(f"{_SRC}/runtime/workers/{resolved_worker}/__init__.py")
    seeds.append(f"{_SRC}/runtime/workers/{resolved_worker}/{resolved_worker}.py")
    # The media worker package imports its helper modules (downloader + binary)
    # from its own __init__.py, so they must ship alongside media.py.
    if resolved_worker == "media":
        seeds.append(f"{_SRC}/runtime/workers/media/downloader.py")
        seeds.append(f"{_SRC}/runtime/workers/media/binary.py")
    seeds.append(f"{_SRC}/capabilities/__init__.py")
    for cap in caps:
        fname = _CAPABILITY_FILES.get(cap)
        if fname is not None:
            seeds.append(f"{_SRC}/capabilities/{fname}")
    if resolved_sink == "csv":
        seeds.append(f"{_SRC}/storage/sinks/csv_sink.py")
    elif resolved_sink == "excel":
        seeds.append(f"{_SRC}/storage/sinks/excel.py")

    # 2) The target site directory only (never other sites), minus blacklist.
    excluded: list[str] = []
    site_files: list[str] = []
    if site_dir.is_dir():
        for path in sorted(site_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(sites_dir).as_posix()
            if _is_blacklisted(rel):
                excluded.append(rel)
                continue
            site_files.append(f"{_SITES}/{rel}")
    seeds.extend(site_files)

    # 3) Real AST import closure over every seed (transitive internal deps).
    files, external_roots = _resolve_import_closure(seeds, sites_dir=sites_dir)

    # 4) Third-party dependencies actually required by the trimmed closure.
    deps: list[str] = ["pydantic", "pyyaml"]
    for root in sorted(external_roots):
        dist = _IMPORT_DISTRIBUTIONS.get(root, root)
        if dist not in deps:
            deps.append(dist)
    if "http" in caps and "httpx" not in deps:
        deps.append("httpx")
    if resolved_sink == "excel" and "openpyxl" not in deps:
        deps.append("openpyxl")

    return ExportPlan(
        site_id=manifest.site_id,
        version=manifest.version,
        worker=resolved_worker,
        sink=resolved_sink,
        capabilities=caps,
        external_bins=list(manifest.external_bins),
        entry_action=manifest.export.entry_action,
        extra_assets=list(manifest.export.extra_assets),
        files=files,
        excluded=sorted(excluded),
        third_party_deps=deps,
    )
