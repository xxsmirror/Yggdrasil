"""Yggdrasil CLI — unified control plane (``ygg``).

Subcommands:
* ``ygg site list``      — scan ``--sites-dir`` and list valid site plugins.
* ``ygg enqueue ...``    — enqueue a work order into the task ledger.
* ``ygg run ...``        — run a worker (watch|graph|media) consuming tasks.
* ``ygg status``         — show task stats, record count, and recent events.

Global options ``--data-dir`` (env ``YGG_DATA_DIR``, fallback ``./.ygg_data``) and
``--sites-dir`` (default ``./sites``) locate runtime data and plugin directories.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import typer

from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_manifest
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.runtime.workers.media import MediaWorker
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

app = typer.Typer(
    help="Yggdrasil — local-first modular web data acquisition infrastructure.",
    no_args_is_help=True,
)
site_app = typer.Typer(help="Inspect discovered site plugins.", no_args_is_help=True)
app.add_typer(site_app, name="site")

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
    _state["data_dir"] = data_dir or Path(os.environ.get("YGG_DATA_DIR", ".ygg_data"))
    _state["sites_dir"] = sites_dir or Path(os.environ.get("YGG_SITES_DIR", "sites"))
    _state["data_dir"].mkdir(parents=True, exist_ok=True)


def _task_store() -> TaskStore:
    return TaskStore(_state["data_dir"] / "tasks.db")


def _record_store() -> RecordStore:
    return RecordStore(_state["data_dir"] / "records.db")


def _event_store() -> EventStore:
    return EventStore(_state["data_dir"] / "events.db")


def _artifact_store() -> ArtifactStore:
    return ArtifactStore(_state["data_dir"] / "artifacts")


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


@app.command()
def enqueue(
    site_id: str = typer.Argument(..., help="Target site plugin id."),
    worker: str = typer.Option(..., "--worker", help="watch | graph | media"),
    action: str = typer.Option(..., "--action", help="Site-defined action name."),
    url: str | None = typer.Option(None, "--url", help="Target URL."),
    key: str | None = typer.Option(None, "--key", help="Idempotency key."),
    priority: int = typer.Option(50, "--priority", min=0, max=100),
) -> None:
    """Enqueue a work order into the task ledger."""
    if worker not in ("watch", "graph", "media"):
        typer.echo(f"invalid worker: {worker}")
        raise typer.Exit(code=1)
    now = datetime.now(UTC)
    task = Task(
        task_id=uuid.uuid4().hex,
        site_id=site_id,
        worker_type=worker,  # type: ignore[arg-type]
        action=action,
        target_url=url,
        params={},
        idempotency_key=key or f"{site_id}:{worker}:{action}:{url or ''}",
        priority=priority,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )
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
    once: bool = typer.Option(False, "--once", help="Process a single task then exit."),
    max_tasks: int = typer.Option(1000, "--max-tasks", min=1, help="Stop after N tasks."),
) -> None:
    """Run a worker consuming tasks from the ledger."""
    if worker not in ("watch", "graph", "media"):
        typer.echo(f"unsupported worker for CLI run: {worker}")
        raise typer.Exit(code=1)
    stores = {
        "task": _task_store(),
        "artifact": _artifact_store(),
        "record": _record_store(),
        "event": _event_store(),
    }
    try:
        if worker == "graph":
            w = GraphWorker(
                task_store=stores["task"],
                artifact_store=stores["artifact"],
                record_store=stores["record"],
                event_store=stores["event"],
                sites_dir=_state["sites_dir"],
            )
        elif worker == "media":
            w = MediaWorker(
                task_store=stores["task"],
                artifact_store=stores["artifact"],
                record_store=stores["record"],
                event_store=stores["event"],
            )
        else:
            w = WatchWorker(
                task_store=stores["task"],
                artifact_store=stores["artifact"],
                record_store=stores["record"],
                event_store=stores["event"],
                sites_dir=_state["sites_dir"],
            )
        if once:
            processed = w.run_once()
            count = 1 if processed is not None else 0
        else:
            processed = w.run_until_empty(max_tasks=max_tasks)
            count = len(processed)
        typer.echo(f"worker={worker} processed={count}")
    finally:
        stores["task"].close()
        stores["record"].close()
        stores["event"].close()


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


if __name__ == "__main__":
    app()


