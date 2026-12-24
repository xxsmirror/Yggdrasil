"""Exporter planner — dependency resolution & minimal-copy planning.

Given a target site plugin, compute the **minimal** set of source files and
third-party dependencies required to build a standalone, client-ready package.
The planner never copies the exporter itself, never copies unused workers or
capabilities, and applies a hard security blacklist (per ``40-security.md``)
to the site directory copy.

The output is a pure :class:`ExportPlan` data object; writing it to disk is the
builder's job (:mod:`yggdrasil.exporter.builder`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from yggdrasil.contracts.errors import SitePluginError
from yggdrasil.runtime.plugin_loader import load_manifest

# Repo-relative source roots the planner reads from.
_SRC = "src/yggdrasil"
_SITES = "sites"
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
}

# The http capability transitively needs these sibling modules.
_HTTP_DEPS: tuple[str, ...] = ("http.py", "auth.py", "proxy.py", "rate_limit.py", "retry.py")

# Third-party dependencies contributed by each capability / sink.
_DEP_HTTP: tuple[str, ...] = ("httpx",)
_DEP_EXCEL: tuple[str, ...] = ("openpyxl",)

# Hard security blacklist (40-security.md): never copied into a deliverable.
_BLACKLIST_NAMES: frozenset[str] = frozenset({".env", ".git", ".ygg_data", "cookies.json"})
_BLACKLIST_SUFFIXES: tuple[str, ...] = (".pyc", ".db", ".sqlite", ".sqlite3", ".cookies")
_BLACKLIST_DIRS: frozenset[str] = frozenset(
    {"__pycache__", "tests", "logs", ".git", ".ygg_data"}
)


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
    if name in _BLACKLIST_NAMES or name.startswith(".env"):
        return True
    for suffix in _BLACKLIST_SUFFIXES:
        if name.endswith(suffix):
            return True
    return False


def _collect_contracts() -> list[str]:
    """Every module under contracts/ (the leaf layer)."""
    base = Path(_SRC) / "contracts"
    return [f"{_SRC}/contracts/{p.name}" for p in sorted(base.glob("*.py"))]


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
    import re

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
    files: list[str] = []

    # 1) contracts (always) + minimal core storage + runtime dispatch.
    files.append(f"{_SRC}/__init__.py")
    files.extend(_collect_contracts())
    files.extend(f"{_SRC}/{p}" for p in _CORE_STORAGE)
    files.extend(f"{_SRC}/{p}" for p in _CORE_RUNTIME)

    # 2) the ONE worker actually used (never the others).
    files.append(f"{_SRC}/runtime/workers/{resolved_worker}/__init__.py")
    files.append(f"{_SRC}/runtime/workers/{resolved_worker}/{resolved_worker}.py")
    # The media worker package imports its helper modules (downloader + binary)
    # from its own __init__.py, so they must ship alongside media.py.
    if resolved_worker == "media":
        files.append(f"{_SRC}/runtime/workers/media/downloader.py")
        files.append(f"{_SRC}/runtime/workers/media/binary.py")

    # 3) capabilities: only what the site declared (http pulls its siblings).
    files.append(f"{_SRC}/capabilities/__init__.py")
    if "http" in caps:
        files.extend(f"{_SRC}/capabilities/{p}" for p in _HTTP_DEPS)
    for cap in caps:
        fname = _CAPABILITY_FILES.get(cap)
        if fname is not None and f"{_SRC}/capabilities/{fname}" not in files:
            files.append(f"{_SRC}/capabilities/{fname}")

    # 4) the selected sink file(s).
    if resolved_sink == "csv":
        files.append(f"{_SRC}/storage/sinks/csv_sink.py")
    elif resolved_sink == "excel":
        files.append(f"{_SRC}/storage/sinks/excel.py")

    # 5) the target site directory only (never other sites), minus blacklist.
    excluded: list[str] = []
    if site_dir.is_dir():
        for path in sorted(site_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(sites_dir).as_posix()
            if _is_blacklisted(rel):
                excluded.append(rel)
                continue
            files.append(f"{_SITES}/{rel}")

    # 6) minimal third-party dependencies.
    deps: list[str] = ["pydantic", "pyyaml"]
    if "http" in caps:
        deps.extend(_DEP_HTTP)
    if resolved_sink == "excel":
        deps.extend(_DEP_EXCEL)
    seen: set[str] = set()
    ordered_deps: list[str] = []
    for dep in deps:
        if dep not in seen:
            seen.add(dep)
            ordered_deps.append(dep)

    return ExportPlan(
        site_id=manifest.site_id,
        version=manifest.version,
        worker=resolved_worker,
        sink=resolved_sink,
        capabilities=caps,
        external_bins=list(manifest.external_bins),
        entry_action=manifest.export.entry_action,
        extra_assets=list(manifest.export.extra_assets),
        files=sorted(set(files)),
        excluded=sorted(excluded),
        third_party_deps=ordered_deps,
    )

