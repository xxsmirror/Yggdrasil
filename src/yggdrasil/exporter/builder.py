"""Exporter builder — materialise a standalone client project on disk.

Given an :class:`~yggdrasil.exporter.planner.ExportPlan`, write a fully
self-contained, independently installable project into the target output
directory:

* a slim ``pyproject.toml`` with only the minimal third-party deps,
* a single-file ``main.py`` entry point (``--url`` / ``--out`` /
  ``--data-dir`` / ``--dry-run`` / ``--mock-file``),
* a slim ``.env.example``,
* an auto-generated delivery ``README.md``,
* an audit ``export_manifest.json``,
* only the trimmed ``src/yggdrasil`` tree and the one target ``sites/<id>``.

The builder never writes runtime data (SQLite / artifacts / logs) and never
copies the exporter itself.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path

from yggdrasil.contracts.errors import SitePluginError
from yggdrasil.exporter._main_template import _MAIN_TEMPLATE
from yggdrasil.exporter.planner import _SITES, _SRC, ExportPlan

REPO_ROOT = Path(__file__).resolve().parents[3]


def _render_main(plan: ExportPlan) -> str:
    """Inject the site/worker/sink tokens into the main.py template."""
    worker_import = {
        "graph": "from yggdrasil.runtime.workers.graph import GraphWorker as WORKER_CLASS",
        "watch": "from yggdrasil.runtime.workers.watch import WatchWorker as WORKER_CLASS",
        "media": "from yggdrasil.runtime.workers.media import MediaWorker as WORKER_CLASS",
    }[plan.worker]
    return (
        _MAIN_TEMPLATE.replace("__SITE_ID__", plan.site_id)
        .replace("__WORKER__", plan.worker)
        .replace("__WORKER_IMPORT__", worker_import)
        .replace("__ACTION__", plan.entry_action)
        .replace("__SINK__", plan.sink)
        .replace("__HTTP_ENABLED__", "True" if "http" in plan.capabilities else "False")
    )


def _render_pyproject(plan: ExportPlan) -> str:
    # Map each dependency to a reasonable lower-bound constraint (never >=0).
    _DEP_CONSTRAINTS: dict[str, str] = {
        "pydantic": ">=2.5,<3",
        "pyyaml": ">=6.0,<7",
        "httpx": ">=0.27,<1",
        "openpyxl": ">=3.1,<4",
        "beautifulsoup4": ">=4.12,<5",
    }
    parts = []
    for d in plan.third_party_deps:
        constraint = _DEP_CONSTRAINTS.get(d, ">=1.0")
        parts.append(f'"{d}{constraint}"')
    deps = ", ".join(parts)
    return (
        "[build-system]\n"
        'requires = ["setuptools>=68", "wheel"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        "[project]\n"
        'name = "yggdrasil-export"\n'
        f'version = "{plan.version}"\n'
        "description = \"Standalone Yggdrasil export for site "
        f"{plan.site_id}\"\n"
        'requires-python = ">=3.11"\n'
        f"dependencies = [{deps}]\n\n"
        "[tool.setuptools.package-dir]\n"
        '"" = "src"\n\n'
        "[tool.setuptools.packages.find]\n"
        'where = ["src"]\n'
    )


def _render_env_example(plan: ExportPlan) -> str:
    lines = [
        "# Environment overrides for the exported site plugin.",
        "# Copy to .env and adjust; all values are read at runtime only.",
    ]
    if "http" in plan.capabilities:
        lines += [
            "# Optional outbound proxy (never hardcode in source):",
            "# YGG_HTTP_PROXY=http://user:pass@host:port",
            "# YGG_HTTPS_PROXY=http://user:pass@host:port",
        ]
    return "\n".join(lines) + "\n"


def _render_readme(plan: ExportPlan) -> str:
    lines = [
        f"# Yggdrasil export — {plan.site_id}",
        "",
        f"Auto-generated standalone delivery of site plugin `{plan.site_id}` (v{plan.version}).",
        "",
        "## Layout",
        "",
        "```",
        "main.py              # single-file entry point",
        "pyproject.toml       # minimal dependencies only",
        "export_manifest.json # audit manifest (included/excluded modules)",
        "src/yggdrasil/       # trimmed core (only what this site needs)",
        f"sites/{plan.site_id}/ # the target site plugin only",
        "```",
        "",
        "## Install",
        "",
        "```powershell",
        "pip install .",
        "```",
        "",
        "## Run",
        "",
        "```powershell",
        "python main.py --url https://example.test/start --out result.csv --sink csv",
        "```",
        "",
        "Use `--mock-file responses.json` to run fully offline against a local",
        "URL->response table (no network).",
        "",
    ]
    if "browser" in plan.capabilities:
        lines += [
            "## Browser environment",
            "",
            "This plugin declared the `browser` capability; install Playwright:",
            "",
            "```powershell",
            "pip install playwright",
            "playwright install chromium",
            "```",
            "",
        ]
    if plan.external_bins:
        bins = ", ".join(plan.external_bins)
        lines += [
            "## External binaries",
            "",
            f"This plugin requires external binaries: {bins}. Make sure each is",
            "on your PATH before running.",
            "",
        ]
    return "\n".join(lines)


def _render_workers_init(plan: ExportPlan) -> str:
    """A trimmed runtime/workers/__init__.py importing ONLY the used worker."""
    cls = {"graph": "GraphWorker", "watch": "WatchWorker", "media": "MediaWorker"}[plan.worker]
    return (
        f'"""Runtime workers (trimmed standalone export — only {plan.worker})."""\n\n'
        f"from yggdrasil.runtime.workers.{plan.worker} import {cls}\n\n"
        f'__all__ = ["{cls}"]\n'
    )


def _render_sinks_init(plan: ExportPlan) -> str:
    """A trimmed storage/sinks/__init__.py importing only the core + selected sinks."""
    imports = [
        "from yggdrasil.storage.sinks.jsonl import JsonlSink",
        "from yggdrasil.storage.sinks.markdown import MarkdownSink",
    ]
    all_names = ["JsonlSink", "MarkdownSink"]
    if plan.sink == "csv":
        imports.append("from yggdrasil.storage.sinks.csv_sink import CsvSink")
        all_names.append("CsvSink")
    elif plan.sink == "excel":
        imports.append("from yggdrasil.storage.sinks.excel import ExcelSink")
        all_names.append("ExcelSink")
    return (
        '"""Export sinks (trimmed standalone export)."""\n\n'
        "from collections.abc import Sequence\n\n"
        "from typing import Protocol, runtime_checkable\n\n"
        "from yggdrasil.contracts.record import Record\n\n"
        + "\n".join(imports) + "\n\n\n"
        "@runtime_checkable\n"
        "class Sink(Protocol):\n"
        '    """Writes a batch of :class:`Record` objects to a destination."""\n\n'
        "    def write(self, records: Sequence[Record]) -> None: ...\n\n\n"
        f'__all__ = ["{all_names[0]}", "{all_names[1]}", "Sink"'
        + "".join(f', "{n}"' for n in all_names[2:])
        + "]\n"
    )


def _copy_files(plan: ExportPlan, out_dir: Path, sites_dir: Path) -> None:
    """Copy every planned file into the output project tree.

    ``src/yggdrasil`` files are read from the parent repo; ``sites/<id>`` files
    are read from the actual ``sites_dir`` (which may be a temp dir in tests).
    """
    for rel in plan.files:
        if rel.startswith(f"{_SITES}/"):
            src = sites_dir / rel[len(_SITES) + 1:]
        else:
            src = REPO_ROOT / rel
        if not src.is_file():
            raise FileNotFoundError(f"planned file missing on disk: {rel}")
        dest = out_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())


def _write_export_tree(plan: ExportPlan, out_dir: Path, sites_dir: Path) -> None:
    """Write the complete standalone project into a fresh directory."""
    _copy_files(plan, out_dir, sites_dir)

    # Overwrite the eager __init__.py files so they only reference the trimmed set.
    (out_dir / _SRC / "runtime" / "workers" / "__init__.py").write_text(
        _render_workers_init(plan), encoding="utf-8"
    )
    (out_dir / _SRC / "storage" / "sinks" / "__init__.py").write_text(
        _render_sinks_init(plan), encoding="utf-8"
    )

    (out_dir / "main.py").write_text(_render_main(plan), encoding="utf-8")
    (out_dir / "pyproject.toml").write_text(_render_pyproject(plan), encoding="utf-8")
    (out_dir / ".env.example").write_text(_render_env_example(plan), encoding="utf-8")
    (out_dir / "README.md").write_text(_render_readme(plan), encoding="utf-8")

    manifest_doc = {
        "site_id": plan.site_id,
        "version": plan.version,
        "worker": plan.worker,
        "sink": plan.sink,
        "capabilities": plan.capabilities,
        "external_bins": plan.external_bins,
        "entry_action": plan.entry_action,
        "extra_assets": plan.extra_assets,
        "included_files": plan.files,
        "excluded_files": plan.excluded,
        "third_party_deps": plan.third_party_deps,
    }
    (out_dir / "export_manifest.json").write_text(
        json.dumps(manifest_doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _assert_removable(target: Path, *, protected_roots: list[Path]) -> None:
    """Reject overwriting protected paths (repo root, sites/src, ancestors)."""
    resolved = target.resolve()
    if resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
        raise SitePluginError(f"refusing to overwrite protected path: {resolved}")
    for root in protected_roots:
        root_resolved = root.resolve()
        if resolved == root_resolved or resolved in root_resolved.parents:
            raise SitePluginError(
                f"refusing to overwrite protected directory: {resolved}"
            )


def _replace_path(src: Path, dst: Path, *, attempts: int = 5) -> None:
    """Rename ``src`` -> ``dst`` with a small retry for transient Windows locks."""
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def build_export(
    plan: ExportPlan,
    out_dir: str | Path,
    *,
    overwrite: bool = False,
    sites_dir: str | Path | None = None,
) -> Path:
    """Materialise the standalone project for ``plan`` into ``out_dir``.

    The package is always built in a sibling temporary directory first. When
    overwriting an existing output directory it is renamed aside only after the
    new tree is complete, then the new tree replaces it and the old directory
    is deleted — so stale files from earlier exports can never linger.
    Returns the output directory path. Raises ``FileExistsError`` when the
    directory already exists and ``overwrite`` is ``False``.
    """
    out_dir = Path(out_dir)
    sites_dir = Path(sites_dir) if sites_dir is not None else REPO_ROOT / _SITES
    if out_dir.exists() and not overwrite:
        raise FileExistsError(
            f"output directory already exists (use --overwrite): {out_dir}"
        )
    if out_dir.exists() and not out_dir.is_dir():
        raise FileExistsError(
            f"output path exists and is not a directory: {out_dir}"
        )

    out_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_dir.parent / f".{out_dir.name}.tmp-{uuid.uuid4().hex[:8]}"
    backup_dir: Path | None = None
    try:
        tmp_dir.mkdir(parents=False, exist_ok=False)
        _write_export_tree(plan, tmp_dir, sites_dir)
        if out_dir.exists():
            _assert_removable(
                out_dir,
                protected_roots=[
                    REPO_ROOT,
                    REPO_ROOT / _SITES,
                    REPO_ROOT / "src",
                    REPO_ROOT / "docs",
                    REPO_ROOT / "tests",
                    sites_dir,
                ],
            )
            backup_dir = out_dir.parent / f".{out_dir.name}.old-{uuid.uuid4().hex[:8]}"
            _replace_path(out_dir, backup_dir)
        _replace_path(tmp_dir, out_dir)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists() and not out_dir.exists():
            _replace_path(backup_dir, out_dir)
        raise
    else:
        if backup_dir is not None:
            shutil.rmtree(backup_dir, ignore_errors=True)
    return out_dir

