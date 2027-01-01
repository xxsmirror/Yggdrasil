"""Yggdrasil CLI — unified control plane (``ygg``).

Subcommands:
* ``ygg site list``      — scan ``--sites-dir`` and list valid site plugins.
* ``ygg site test ...``  — run one site action in isolation (bypasses the task queue).
* ``ygg enqueue ...``    — enqueue a work order into the task ledger.
* ``ygg run ...``        — run a worker (watch|graph|media) consuming tasks.
* ``ygg status``         — show task stats, record count, and recent events.
* ``ygg ui``             — start the optional local web console (requires [ui]).

Global options ``--data-dir`` (env ``YGG_DATA_DIR``, fallback ``./.ygg_data``) and
``--sites-dir`` (default ``./sites``) locate runtime data and plugin directories.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

from yggdrasil.contracts.config import configure_logging, default_log_level
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import _validate_site_id, load_manifest
from yggdrasil.runtime.runner import run_worker_pool
from yggdrasil.runtime.scheduler import run_loop as scheduler_run_loop
from yggdrasil.runtime.scheduler import tick as scheduler_tick
from yggdrasil.runtime.site_test import run_site_test
from yggdrasil.storage.gc import collect_storage_stats, format_bytes, run_storage_gc
from yggdrasil.storage.lock import MaintenanceLockError
from yggdrasil.storage.policy import StoragePolicy
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

app = typer.Typer(
    help="Yggdrasil — local-first modular web data acquisition infrastructure.",
    no_args_is_help=True,
)
site_app = typer.Typer(help="Inspect and scaffold site plugins.", no_args_is_help=True)
app.add_typer(site_app, name="site")
schedule_app = typer.Typer(help="Periodic task dispatch.", no_args_is_help=True)
app.add_typer(schedule_app, name="schedule")
storage_app = typer.Typer(help="Storage stats and lifecycle GC.", no_args_is_help=True)
app.add_typer(storage_app, name="storage")
tasks_app = typer.Typer(help="Controlled task queue maintenance.", no_args_is_help=True)
app.add_typer(tasks_app, name="tasks")
docs_app = typer.Typer(help="Auto-generated documentation from code facts.", no_args_is_help=True)
app.add_typer(docs_app, name="docs")

# Module-level config populated by the root callback (single-process CLI).
_state: dict[str, Path] = {"data_dir": Path(".ygg_data"), "sites_dir": Path("sites")}


@app.callback()
def _root(
    data_dir: Path | None = typer.Option(  # noqa: B008
        None, "--data-dir", envvar="YGG_DATA_DIR", help="Runtime data directory."
    ),
    sites_dir: Path | None = typer.Option(  # noqa: B008
        None, "--sites-dir", envvar="YGG_SITES_DIR", help="Site plugins directory."
    ),
) -> None:
    """Configure global data / sites directories for all subcommands."""
    configure_logging()
    _state["data_dir"] = data_dir or Path(os.environ.get("YGG_DATA_DIR", ".ygg_data"))
    _state["sites_dir"] = sites_dir or Path(os.environ.get("YGG_SITES_DIR", "sites"))


def _ensure_data_dir() -> Path:
    """Create ``data_dir`` lazily only on commands that actually write data."""
    data_dir = _state["data_dir"]
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def _task_store() -> TaskStore:
    return TaskStore(_state["data_dir"] / "tasks.db")


def _record_store() -> RecordStore:
    return RecordStore(_state["data_dir"] / "records.db")


def _event_store() -> EventStore:
    return EventStore(_state["data_dir"] / "events.db")


@site_app.command("list")
def site_list() -> None:
    """List all valid site plugins (mode, workers, capabilities)."""
    sites_dir = _state["sites_dir"]
    if not sites_dir.is_dir():
        typer.echo(f"sites directory not found: {sites_dir}")
        raise typer.Exit(code=1)
    found = False
    for entry in sorted(sites_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith("_"):
            continue
        manifest_path = entry / "manifest.yaml"
        if not manifest_path.is_file():
            continue
        try:
            manifest = load_manifest(sites_dir, entry.name)
        except Exception as exc:  # noqa: BLE001 - report and continue
            typer.echo(f"[invalid] {entry.name}: {exc}")
            continue
        found = True
        typer.echo(
            f"{manifest.site_id}\tmode={manifest.mode}\t"
            f"workers={','.join(manifest.workers)}\t"
            f"capabilities={','.join(manifest.capabilities) or '-'}"
        )
    if not found:
        typer.echo("no valid site plugins found")


@site_app.command("new")
def site_new(
    site_id: str = typer.Argument(..., help="Target site plugin id (alnum, '_', '-')."),
    mode: str = typer.Option("lite", "--mode", help="lite | full"),
    worker: str = typer.Option("graph", "--worker", help="graph | watch | media"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing site dir."),
) -> None:
    """Scaffold a compliant site plugin under ``sites/<site_id>/``."""
    if mode not in ("lite", "full"):
        typer.echo(f"invalid mode: {mode} (expected lite|full)")
        raise typer.Exit(code=1)
    if worker not in ("watch", "graph", "media"):
        typer.echo(f"invalid worker: {worker} (expected graph|watch|media)")
        raise typer.Exit(code=1)
    try:
        _validate_site_id(site_id)
    except Exception as exc:  # noqa: BLE001 - surface validation error cleanly
        typer.echo(str(exc))
        raise typer.Exit(code=1)

    base = _state["sites_dir"] / site_id
    if base.exists() and not force:
        typer.echo(f"site already exists: {base} (use --force to overwrite)")
        raise typer.Exit(code=1)

    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.yaml").write_text(
        "\n".join(
            [
                f"site_id: {site_id}",
                f"name: {site_id}",
                'version: "1.0"',
                f"mode: {mode}",
                f"workers: [{worker}]",
                "capabilities: []",
                "external_bins: []",
                "rate_limit:",
                "  requests_per_minute: 30",
                "  max_concurrency: 2",
                "default_sinks: [json]",
                "export:",
                f"  entry_worker: {worker}",
                "  entry_action: poll",
                "  default_sink: json",
                "  extra_assets: []",
                "schedules: []",
                "",
            ]
        ),
        encoding="utf-8",
    )

    if mode == "lite":
        (base / "parser.py").write_text(
            "from yggdrasil.contracts.plugin import PluginResult\n"
            "\n"
            "\n"
            "def parse(artifact, raw_bytes):\n"
            "    \"\"\"Parse an already-fetched artifact into structured records.\"\"\"\n"
            "    return PluginResult()\n",
            encoding="utf-8",
        )
    else:
        (base / "connector.py").write_text(
            "from yggdrasil.contracts.plugin import PluginResult\n"
            "\n"
            "\n"
            "def run(task, ctx):\n"
            "    \"\"\"Full-mode entry point: collect data via the gated ctx.\"\"\"\n"
            "    return PluginResult()\n",
            encoding="utf-8",
        )

    parser_test = (
        [
            "def test_lite_has_parser(site_id: str) -> None:",
            "    plugin = load_plugin(SITES_DIR.parent, site_id)",
            '    assert plugin["parser"] is not None',
        ]
        if mode == "lite"
        else [
            "def test_full_has_no_parser(site_id: str) -> None:",
            "    plugin = load_plugin(SITES_DIR.parent, site_id)",
            '    assert plugin["parser"] is None',
        ]
    )

    (base / "tests").mkdir(parents=True, exist_ok=True)
    (base / "tests" / f"test_{site_id}.py").write_text(
        "\n".join(
            [
                f'"""Offline skeleton test for site plugin {site_id!r}."""',
                "",
                "from __future__ import annotations",
                "",
                "from pathlib import Path",
                "",
                "import pytest",
                "",
                "from yggdrasil.runtime.plugin_loader import load_plugin",
                "",
                "SITES_DIR = Path(__file__).resolve().parents[1]",
                "",
                "",
                "@pytest.fixture",
                "def site_id() -> str:",
                f"    return {site_id!r}",
                "",
                "",
                "def test_plugin_loads(site_id: str) -> None:",
                "    plugin = load_plugin(SITES_DIR.parent, site_id)",
                "    assert plugin[\"manifest\"].site_id == site_id",
                "",
                "",
                *parser_test,
                "",
                "",
                "def test_no_forbidden_imports(site_id: str) -> None:",
                "    \"\"\"Generated plugin stays inside the AST import boundary.\"\"\"",
                "    from tests.architecture._linter import scan_file",
                "",
                "    for name in (\"parser.py\", \"connector.py\"):",
                "        path = SITES_DIR.parent / site_id / name",
                "        if path.is_file():",
                "            assert scan_file(path) == []",
                "",
                "",
                "",
            ]
        ),
        encoding="utf-8",
    )
    typer.echo(f"scaffolded {mode} site {site_id!r} at {base}")


def _record_brief(rec: Any) -> str:
    """One-line ``entity_key`` / ``title`` / key-metric summary for ``site test``."""
    data = rec.data if isinstance(rec.data, dict) else {}
    title = data.get("title") or data.get("name") or "-"
    parts = []
    if data.get("rank") is not None:
        parts.append(f"rank={data['rank']}")
    if "metric_value" in data:
        name = data.get("metric_name")
        parts.append(f"{name}={data['metric_value']}" if name else f"metric={data['metric_value']}")
    if data.get("score") is not None:
        parts.append(f"score={data['score']}")
    metric_text = ", ".join(parts) if parts else "-"
    return f"entity_key={rec.entity_key} | title={title} | {metric_text}"


@site_app.command("test")
def site_test(
    site_id: str = typer.Argument(..., help="Target site plugin id."),
    action_pos: str | None = typer.Argument(
        None, metavar="action", help="Action name (shorthand for --action).",
    ),
    action: str | None = typer.Option(None, "--action", "-a", help="Site-defined action name."),
    save_debug: bool = typer.Option(False, "--save-debug", help="Write a JSON debug report."),
) -> None:
    """Test one site action immediately without touching the production task queue."""
    try:
        report = run_site_test(
            site_id,
            action=action or action_pos,
            save_debug=save_debug,
            sites_dir=_state["sites_dir"],
            data_dir=_state["data_dir"],
        )
    except Exception as exc:
        typer.echo(f"site test error: {type(exc).__name__}: {exc}")
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"site={report.site_id} action={report.action} worker={report.worker_type} "
        f"proxy_mode={report.proxy_mode} status={report.status} "
        f"elapsed={report.elapsed_seconds:.3f}s"
    )
    typer.echo(f"records: {len(report.records)}")
    if report.records:
        typer.echo("sample records (up to 5):")
        for idx, rec in enumerate(report.records[:5], start=1):
            typer.echo(f"  {idx}. {_record_brief(rec)}")
    if report.artifact_paths:
        typer.echo("raw snapshots:")
        for path in report.artifact_paths:
            typer.echo(f"  {path}")
    if report.debug_path is not None:
        typer.echo(f"debug report: {report.debug_path}")
    if not report.ok:
        typer.echo(f"site test failed: {report.error or report.status}")
        raise typer.Exit(code=1)


@app.command()
def enqueue(
    site_id: str = typer.Argument(..., help="Target site plugin id."),
    worker: str = typer.Option(..., "--worker", help="watch | graph | media"),
    action: str = typer.Option(..., "--action", help="Site-defined action name."),
    url: str | None = typer.Option(None, "--url", help="Target URL."),
    key: str | None = typer.Option(None, "--key", help="Idempotency key."),
    payload_json: str | None = typer.Option(
        None,
        "--payload-json",
        "--params-json",
        help='JSON object stored as task.params, e.g. \'{"limit": 5}\'.',
    ),
    priority: int = typer.Option(50, "--priority", min=0, max=100),
) -> None:
    """Enqueue a work order into the task ledger."""
    if worker not in ("watch", "graph", "media"):
        typer.echo(f"invalid worker: {worker}")
        raise typer.Exit(code=1)
    params: dict[str, Any] = {}
    if payload_json is not None:
        try:
            parsed = json.loads(payload_json)
        except json.JSONDecodeError as exc:
            typer.echo(f"invalid --payload-json: {exc}")
            raise typer.Exit(code=1) from exc
        if not isinstance(parsed, dict):
            typer.echo("--payload-json must be a JSON object")
            raise typer.Exit(code=1)
        params = parsed
    now = datetime.now(UTC)
    task = Task(
        task_id=uuid.uuid4().hex,
        site_id=site_id,
        worker_type=worker,  # type: ignore[arg-type]
        action=action,
        target_url=url,
        params=params,
        idempotency_key=key or f"{site_id}:{worker}:{action}:{url or ''}",
        priority=priority,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )
    _ensure_data_dir()
    store = _task_store()
    try:
        _, inserted = store.enqueue(task, now=now)
        typer.echo(
            f"enqueued {site_id}/{worker}/{action} -> "
            f"{'inserted' if inserted else 'deduplicated'}"
        )
    finally:
        store.close()



@app.command()
def run(
    worker: str = typer.Option(..., "--worker", help="watch | graph | media"),
    site: str | None = typer.Option(None, "--site", help="Only claim tasks for this site_id."),
    once: bool = typer.Option(False, "--once", help="Process a single task then exit."),
    max_tasks: int = typer.Option(1000, "--max-tasks", min=1, help="Stop after N tasks."),
    concurrency: int = typer.Option(
        1, "--concurrency", "-c", min=1, help="Number of worker threads (per-site limits are shared)."
    ),
) -> None:
    """Run a worker consuming tasks from the ledger."""
    if worker not in ("watch", "graph", "media"):
        typer.echo(f"unsupported worker for CLI run: {worker}")
        raise typer.Exit(code=1)
    # Production CLI worker runs enable transparent Zstd snapshot compression
    # by default when [lake]/zstandard is installed (YGG_ARTIFACT_COMPRESS=0
    # explicitly disables it; bare Python ArtifactStore stays uncompressed).
    # Scope the env default strictly to run_worker_pool so in-process callers
    # (e.g. Typer CliRunner tests) never observe leaked environment state.
    had_env = "YGG_ARTIFACT_COMPRESS" in os.environ
    prev_env = os.environ.get("YGG_ARTIFACT_COMPRESS")
    os.environ.setdefault("YGG_ARTIFACT_COMPRESS", "1")
    try:
        stats = run_worker_pool(
            worker,
            _state["data_dir"],
            _state["sites_dir"],
            concurrency=concurrency,
            max_tasks=max_tasks,
            once=once,
            site_id=site,
        )
    finally:
        if had_env and prev_env is not None:
            os.environ["YGG_ARTIFACT_COMPRESS"] = prev_env
        else:
            os.environ.pop("YGG_ARTIFACT_COMPRESS", None)
    typer.echo(
        f"worker={worker} processed={stats.processed} "
        f"succeeded={stats.succeeded} failed={stats.failed}"
    )


def _safe_manifest(sites_dir: Path, name: str):
    """Load a site manifest, returning ``None`` when invalid (never raises)."""
    try:
        return load_manifest(sites_dir, name)
    except Exception:  # noqa: BLE001 - invalid sites are skipped, not fatal
        return None


def _discovered_site_ids() -> list[str]:
    """Return the site ids of all valid plugins under the configured sites dir."""
    sites_dir = _state["sites_dir"]
    ids: list[str] = []
    if not sites_dir.is_dir():
        return ids
    for entry in sorted(sites_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith("_"):
            continue
        if not (entry / "manifest.yaml").is_file():
            continue
        manifest = _safe_manifest(sites_dir, entry.name)
        if manifest is not None:
            ids.append(manifest.site_id)
    return ids


@app.command()
def status() -> None:
    """Show task status stats, total records, and the last 5 events."""
    if not _state["data_dir"].is_dir():
        typer.echo("task status counts:")
        for status_name in (
            "pending",
            "leased",
            "retry_wait",
            "succeeded",
            "dead_letter",
            "cancelled",
        ):
            typer.echo(f"  {status_name}: 0")
        typer.echo("total tasks: 0")
        typer.echo("total records: 0")
        typer.echo("recent events:")
        return
    task_store = _task_store()
    record_store = _record_store()
    event_store = _event_store()
    try:
        typer.echo("task status counts:")
        for status_name in (
            "pending",
            "leased",
            "retry_wait",
            "succeeded",
            "dead_letter",
            "cancelled",
        ):
            typer.echo(f"  {status_name}: {task_store.count_by_status(status_name)}")
        typer.echo(f"total tasks: {task_store.count_all()}")
        total_records = sum(
            len(record_store.list_by_site(sid, limit=10**9))
            for sid in _discovered_site_ids()
        )
        typer.echo(f"total records: {total_records}")
        typer.echo("recent events:")
        for event in event_store.query(limit=5):
            typer.echo(
                f"  [{event.created_at.isoformat()}] {event.event_type} "
                f"{event.site_id}: {event.message}"
            )
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


@tasks_app.command("purge")
def tasks_purge(
    status: str | None = typer.Option(
        None, "--status", help="Only tasks with this status (e.g. pending)."
    ),
    worker: str | None = typer.Option(
        None, "--worker", help="Only tasks for this worker_type (e.g. graph)."
    ),
    action: str | None = typer.Option(
        None, "--action", help="Only tasks with this action (e.g. fetch_entity)."
    ),
    site: str | None = typer.Option(
        None, "--site", help="Only tasks for this site_id."
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Actually delete matching tasks (default is dry-run preview only).",
    ),
    all_tasks: bool = typer.Option(
        False,
        "--all",
        help="Explicitly confirm an unfiltered purge of ALL tasks (requires --apply).",
    ),
) -> None:
    """Preview or delete matching tasks (dry-run by default; pass --apply)."""
    has_filter = any(value for value in (status, worker, action, site))
    if apply and not has_filter and not all_tasks:
        typer.echo(
            "tasks purge refused: unfiltered deletion of all tasks requires "
            "--all together with --apply (or provide --status/--worker/--action/--site)."
        )
        raise typer.Exit(code=1)
    if not (_state["data_dir"] / "tasks.db").is_file():
        if not apply:
            typer.echo("tasks purge dry-run (nothing deleted; pass --apply to delete):")
            typer.echo("total matched: 0")
        else:
            typer.echo("tasks purge applied: deleted 0 task(s)")
        return
    store = _task_store()
    try:
        groups = store.count_purge_groups(
            status=status, worker_type=worker, action=action, site_id=site
        )
        total = sum(group.count for group in groups)
        if not apply:
            typer.echo("tasks purge dry-run (nothing deleted; pass --apply to delete):")
            for group in groups:
                typer.echo(
                    f"  site_id={group.site_id} worker={group.worker_type} "
                    f"action={group.action} status={group.status} count={group.count}"
                )
            typer.echo(f"total matched: {total}")
            return
        deleted = store.delete_tasks(
            status=status,
            worker_type=worker,
            action=action,
            site_id=site,
            allow_unfiltered=all_tasks,
        )
        typer.echo(f"tasks purge applied: deleted {deleted} task(s)")
    finally:
        store.close()


@schedule_app.command("run")
def schedule_run(
    once: bool = typer.Option(False, "--once", help="Run a single tick then exit."),
    max_ticks: int = typer.Option(1, "--max-ticks", min=1, help="Run N ticks then exit."),
    poll_interval: float = typer.Option(5.0, "--poll-interval", min=0.0, help="Seconds between ticks."),
) -> None:
    """Scan site manifests and dispatch scheduled tasks into the ledger.

    Combine with ``ygg run --worker <watch|graph|media>`` to actually execute the
    dispatched tasks: run this scheduler in one process (or cron) and a worker
    in another; they coordinate purely through the TaskStore ledger.
    """
    _ensure_data_dir()
    store = _task_store()
    try:
        if once:
            enqueued = scheduler_tick(store, _state["sites_dir"])
        else:
            enqueued = scheduler_run_loop(
                store,
                _state["sites_dir"],
                max_ticks=max_ticks,
                poll_interval=poll_interval,
            )
        typer.echo(f"scheduler dispatched {len(enqueued)} task(s)")
    finally:
        store.close()


@storage_app.command("stats")
def storage_stats() -> None:
    """Print disk usage, SQLite table rows, and record distributions per layer."""
    report = collect_storage_stats(_state["data_dir"])
    typer.echo(f"storage stats: {report.data_dir}")
    header = f"{'LAYER':<12} {'FILES':>8} {'BYTES':>14}  {'SIZE':<12}"
    typer.echo(header)
    typer.echo("-" * len(header))
    for name, layer in report.layers.items():
        typer.echo(
            f"{name:<12} {layer.file_count:>8} {layer.byte_size:>14}  "
            f"{format_bytes(layer.byte_size):<12}"
        )
    typer.echo(
        f"total: files={report.total_files} bytes={report.total_bytes} "
        f"({format_bytes(report.total_bytes)})"
    )

    db_layer = report.layers["db"]
    typer.echo("sqlite tables (rows):")
    if db_layer.tables:
        for table, count in sorted(db_layer.tables.items()):
            typer.echo(f"  {table}: {count}")
    else:
        typer.echo("  (none)")

    def _fmt_dist(dist: dict[str, int]) -> str:
        if not dist:
            return "-"
        items = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        return ", ".join(f"{k}={v}" for k, v in items)

    typer.echo(f"records by site_id: {_fmt_dist(db_layer.by_site)}")
    typer.echo(f"records by schema_id: {_fmt_dist(db_layer.by_schema)}")
    art = report.layers["artifacts"]
    typer.echo(
        f"snapshots by retention: normal={art.by_retention.get('normal', 0)} "
        f"diagnostic={art.by_retention.get('diagnostic', 0)}"
    )

    if report.lake_info:
        info = report.lake_info
        typer.echo("lake cold archive:")
        watermarks = info.get("watermarks") or {}
        if watermarks:
            for sid, wm in sorted(watermarks.items()):
                typer.echo(f"  watermark {sid}: archived_before_utc={wm}")
        else:
            typer.echo("  watermark: (none)")
        typer.echo(
            f"  batches: {info['batch_count']} (archived rows={info['batch_rows']})"
        )
        typer.echo(
            f"  entities cards: files={info['entity_files']} "
            f"size={format_bytes(info['entity_bytes'])}"
        )
        typer.echo(
            f"  rollups: files={info['rollup_files']} "
            f"size={format_bytes(info['rollup_bytes'])}"
        )


@storage_app.command("archive")
def storage_archive(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview archive without writing Parquet or deleting rows."
    ),
    older_than_days: int | None = typer.Option(
        None, "--older-than-days", min=0, help="Override policy hot_days cutoff."
    ),
    schema: str | None = typer.Option(
        None, "--schema", help="Only archive this schema_id."
    ),
) -> None:
    """Two-phase atomic archive of hot records into Parquet (Zstd) + entity cards."""
    from yggdrasil.storage.archiver import run_storage_archive

    if not dry_run:
        _ensure_data_dir()
    try:
        report = run_storage_archive(
            _state["data_dir"],
            StoragePolicy(),
            dry_run=dry_run,
            older_than_days=older_than_days,
            schema_id=schema,
        )
    except MaintenanceLockError as exc:
        typer.echo(f"storage archive 无法执行（维护任务冲突）：{exc}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        typer.echo(f"storage archive failed: {exc}")
        raise typer.Exit(code=1) from exc

    mode = "dry-run (nothing written/deleted)" if dry_run else "completed"
    typer.echo(f"storage archive {mode}:")
    for sid, cutoff in sorted(report.cutoff_by_schema.items()):
        typer.echo(
            f"  {sid}: cutoff={cutoff} rows={report.rows_by_schema.get(sid, 0)}"
        )
    typer.echo(
        f"  batches={report.batches_written} rows_archived={report.rows_archived} "
        f"hot_rows_deleted={report.hot_rows_deleted}"
    )
    typer.echo(
        f"  entity files updated={report.entity_files_updated} "
        f"cards={report.entity_cards} parquet written={format_bytes(report.parquet_bytes_written)}"
    )
    typer.echo(f"  manifest_updated={report.manifest_updated}")


@storage_app.command("rollup")
def storage_rollup(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview rollup without writing or pruning Parquet."
    ),
    schema: str | None = typer.Option(
        None, "--schema", help="Only roll up this schema_id."
    ),
) -> None:
    """Roll up cold lake detail into monthly / daily summary Parquet tables."""
    from yggdrasil.storage.rollup import run_storage_rollup

    if not dry_run:
        _ensure_data_dir()
    try:
        report = run_storage_rollup(
            _state["data_dir"],
            StoragePolicy(),
            dry_run=dry_run,
            schema_id=schema,
        )
    except MaintenanceLockError as exc:
        typer.echo(f"storage rollup 无法执行（维护任务冲突）：{exc}")
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        typer.echo(f"storage rollup failed: {exc}")
        raise typer.Exit(code=1) from exc

    mode = "dry-run (nothing written/pruned)" if dry_run else "completed"
    typer.echo(f"storage rollup {mode}:")
    typer.echo(
        f"  monthly files={report.monthly_rollups_written} rows={report.monthly_rows}; "
        f"daily files={report.daily_rollups_written} rows={report.daily_rows}"
    )
    typer.echo(
        f"  detail pruned rows={report.detail_rows_pruned} "
        f"(deleted_files={report.detail_files_deleted}, "
        f"rewritten_files={report.detail_files_rewritten})"
    )
    if report.skipped_schemas:
        for sid, reason in sorted(report.skipped_schemas.items()):
            typer.echo(f"  skipped {sid}: {reason}")
    typer.echo(f"  manifest_updated={report.manifest_updated}")


@storage_app.command("gc")
def storage_gc(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview reclamation without deleting anything."
    ),
) -> None:
    """Run snapshot TTL/quota eviction and DB row TTL cleanup."""
    if not dry_run:
        _ensure_data_dir()
    try:
        report = run_storage_gc(
            _state["data_dir"], StoragePolicy(), dry_run=dry_run
        )
    except MaintenanceLockError as exc:
        typer.echo(f"storage gc 无法执行（维护任务冲突）：{exc}")
        raise typer.Exit(code=1) from exc
    mode = "dry-run (nothing deleted)" if dry_run else "completed"
    typer.echo(f"storage gc {mode}:")
    typer.echo(
        f"  snapshots deleted: {report.files_deleted} "
        f"(ttl={report.ttl_artifacts_deleted}, quota={report.quota_artifacts_evicted}), "
        f"bytes={report.artifacts_bytes_freed} ({format_bytes(report.artifacts_bytes_freed)})"
    )
    typer.echo(
        f"  rows deleted: {report.rows_deleted} "
        f"(tasks_succeeded={report.tasks_deleted}, events={report.events_deleted})"
    )
    typer.echo(
        f"  sqlite bytes reclaimed: {report.db_bytes_reclaimed}; "
        f"total bytes freed: {report.bytes_freed} ({format_bytes(report.bytes_freed)})"
    )
    if report.vacuum_errors:
        typer.echo("  vacuum warnings:")
        for err in report.vacuum_errors:
            typer.echo(f"    {err}")


@docs_app.command("sync")
def docs_sync_cmd(
    check: bool = typer.Option(
        False, "--check", help="Verify docs match code facts without writing; exit 1 on drift."
    ),
    docs_dir: Path | None = typer.Option(
        None, "--docs-dir", help="Output docs directory (default: repository docs/)."
    ),
) -> None:
    """Generate docs/CLI_REFERENCE.md and docs/SITES_CATALOG.md from code facts."""
    from yggdrasil.runtime.docs_sync import sync_documents

    items = sync_documents(
        docs_dir=docs_dir,
        sites_dir=_state["sites_dir"],
        check=check,
    )
    if check:
        stale = [item for item in items if item.changed]
        for item in items:
            if item.changed:
                typer.echo(f"[stale] {item.path}")
            else:
                typer.echo(f"[ok] {item.path} is up to date")
        if stale:
            typer.echo("documentation drift detected; run `ygg docs sync` to regenerate")
            raise typer.Exit(code=1)
        typer.echo("documentation is up to date")
        return

    for item in items:
        state_text = "updated" if item.changed else "unchanged"
        typer.echo(f"{state_text}: {item.path}")


def _ui_already_running(url: str) -> bool:
    """Return True if a healthy Yggdrasil UI instance already serves ``url``."""
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=1.0) as resp:
            if resp.status != 200:
                return False
            body = json.loads(resp.read().decode("utf-8"))
            return isinstance(body, dict) and body.get("status") == "ok"
    except Exception:  # noqa: BLE001 - connection refused / non-JSON means not running
        return False


def _is_loopback_bind_host(host: str) -> bool:
    """Return True for loopback bind addresses accepted by the local console."""
    value = host.strip().lower()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return value in {"127.0.0.1", "localhost", "::1"}


def _load_ui_dotenv() -> None:
    """Load repo ``.env`` defaults (e.g. proxy vars) without overriding env vars."""
    env_path = Path(".env")
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, sep, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not sep or not key or not key.isidentifier():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        os.environ.setdefault(key, value)


@app.command("ui")
def ui_console(
    host: str = typer.Option(
        "127.0.0.1", "--host", help="Bind address (keep loopback 127.0.0.1 for local use)."
    ),
    port: int = typer.Option(8765, "--port", min=1, max=65535, help="Local HTTP port."),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Do not automatically open the browser."
    ),
) -> None:
    """Start the local web console with built-in scheduled collection (needs [ui])."""
    # Lazy imports only: core `ygg` and `ygg-export` must work without [ui], and
    # the AST boundary audit forbids importing `yggdrasil.ui` from `runtime`.
    import importlib
    import threading
    import webbrowser

    try:
        uvicorn = importlib.import_module("uvicorn")
        ui_app_module = importlib.import_module("yggdrasil.ui.app")
    except ImportError as exc:
        typer.echo(
            "本地控制台需要可选依赖 [ui]（fastapi、uvicorn），当前环境未安装。\n"
            '请先执行安装命令：python -m pip install -e ".[ui]"\n'
            f"原始导入错误：{exc}"
        )
        raise typer.Exit(code=1) from exc

    _load_ui_dotenv()
    auth_token = (os.environ.get("YGG_UI_AUTH_TOKEN") or "").strip() or None
    if not _is_loopback_bind_host(host):
        if not auth_token:
            typer.echo(
                "安全风险：ygg ui 仅允许绑定本机回环地址（127.0.0.1 / localhost / ::1）。\n"
                "如需绑定非回环地址，请先显式配置认证令牌环境变量 YGG_UI_AUTH_TOKEN，"
                "请求需携带 Authorization: Bearer <token>。"
            )
            raise typer.Exit(code=1)
        typer.echo(
            "警告：正在绑定非回环地址，已启用 YGG_UI_AUTH_TOKEN Bearer/Token 认证保护。"
        )

    url_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{url_host}:{port}"

    # Single-instance protection: reuse an already-running local instance.
    if _ui_already_running(url):
        typer.echo(f"Yggdrasil 本地后台已在运行：{url}（本次不重复启动）")
        if not no_browser:
            webbrowser.open(url)
        return

    data_path = Path(_state["data_dir"])
    data_path.mkdir(parents=True, exist_ok=True)
    pid_path = data_path / "ui.pid"

    app_obj = ui_app_module.create_app(
        data_dir=data_path,
        sites_dir=_state["sites_dir"],
        auth_token=auth_token,
    )
    uvicorn_level = default_log_level().lower()
    if uvicorn_level not in ("critical", "error", "warning", "info", "debug", "trace"):
        uvicorn_level = "info"
    config = uvicorn.Config(app_obj, host=host, port=port, log_level=uvicorn_level)
    server = uvicorn.Server(config)
    app_obj.state.uvicorn_server = server

    if not no_browser:
        timer = threading.Timer(1.0, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    typer.echo(f"Yggdrasil 本地控制台启动中：{url}（默认仅绑定本地回环地址，按 Ctrl+C 停止）")

    pid_path.write_text(str(os.getpid()), encoding="utf-8")
    try:
        server.run()
    finally:
        try:
            if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    app()


