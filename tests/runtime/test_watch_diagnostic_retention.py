"""Watch marks snapshots diagnostic on failure or zero-record results."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import yaml

from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

T0 = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)

ZERO_RECORD_CONNECTOR = '''from yggdrasil.contracts.plugin import PluginResult


def run(task, ctx):
    art = ctx.artifact_writer(
        b"<html>empty board page</html>",
        source_url="https://demo.test/empty",
        content_type="text/html",
        http_status=200,
    )
    return PluginResult(artifacts=[art], records=[])
'''

NONEMPTY_CONNECTOR = '''from datetime import UTC, datetime
from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record


def run(task, ctx):
    art = ctx.artifact_writer(
        b"<html>normal board page</html>",
        source_url="https://demo.test/ok",
        content_type="text/html",
        http_status=200,
    )
    rec = Record(
        record_id=task.task_id + "-r",
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=art.artifact_id,
        schema_id="ranking.item",
        schema_version="1.0",
        entity_key="e1",
        content_hash="a" * 64,
        data={"title": "ok"},
        extracted_at=task.created_at or datetime.now(UTC),
    )
    return PluginResult(artifacts=[art], records=[rec])
'''

FAILING_CONNECTOR = '''from yggdrasil.contracts.plugin import PluginResult


def run(task, ctx):
    ctx.artifact_writer(
        b"<html>crashed before parse finished</html>",
        source_url="https://demo.test/crash",
        content_type="text/html",
        http_status=200,
    )
    raise RuntimeError("simulated connector crash after fetch")
'''


def _make_site(root: Path, site_id: str, code: str) -> Path:
    site_dir = root / site_id
    site_dir.mkdir(parents=True)
    (site_dir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "site_id": site_id,
                "name": site_id,
                "version": "1.0",
                "mode": "full",
                "workers": ["watch"],
                "capabilities": ["artifact_writer"],
                "rate_limit": {"requests_per_minute": 6000, "max_concurrency": 1},
                "export": {
                    "entry_worker": "watch",
                    "entry_action": "poll",
                    "default_sink": "json",
                    "extra_assets": [],
                },
            }
        ),
        encoding="utf-8",
    )
    (site_dir / "connector.py").write_text(code, encoding="utf-8")
    return site_dir


def _run_one(tmp_path: Path, site_id: str, code: str, max_attempts: int = 1) -> tuple:
    sites_root = tmp_path / "sites"
    _make_site(sites_root, site_id, code)
    task_store = TaskStore(tmp_path / f"{site_id}_tasks.db")
    record_store = RecordStore(tmp_path / f"{site_id}_records.db")
    event_store = EventStore(tmp_path / f"{site_id}_events.db")
    artifact_store = ArtifactStore(tmp_path / f"{site_id}_artifacts")
    worker = WatchWorker(
        task_store=task_store,
        artifact_store=artifact_store,
        record_store=record_store,
        event_store=event_store,
        sites_dir=sites_root,
    )
    task = Task(
        task_id=f"{site_id}-task-1",
        site_id=site_id,
        worker_type="watch",
        action="poll",
        idempotency_key=f"{site_id}:1",
        priority=10,
        max_attempts=max_attempts,
        next_run_at=T0,
        created_at=T0,
        updated_at=T0,
    )
    task_store.enqueue(task, now=T0)
    worker.run_once(now=T0)
    stored = task_store.get_task(task.task_id)
    assert stored is not None
    arts = list(worker.last_artifacts)
    task_store.close()
    record_store.close()
    event_store.close()
    return stored, arts, artifact_store


def test_watch_zero_records_marks_artifact_diagnostic(tmp_path: Path) -> None:
    stored, arts, store = _run_one(tmp_path, "zero_rec", ZERO_RECORD_CONNECTOR)
    assert stored.status == "succeeded"
    assert len(arts) == 1
    assert store.get_retention_class(arts[0]) == "diagnostic"
    # Raw snapshot is still readable transparently.
    assert store.read_bytes(arts[0]) == b"<html>empty board page</html>"


def test_watch_nonzero_records_keeps_normal_retention(tmp_path: Path) -> None:
    stored, arts, store = _run_one(tmp_path, "nonzero_rec", NONEMPTY_CONNECTOR)
    assert stored.status == "succeeded"
    assert len(arts) == 1
    assert store.get_retention_class(arts[0]) == "normal"


def test_watch_exception_marks_already_saved_snapshots_diagnostic(
    tmp_path: Path,
) -> None:
    stored, arts, store = _run_one(tmp_path, "crash_rec", FAILING_CONNECTOR)
    assert stored.status == "dead_letter"
    # last_artifacts is only published on full success; locate the saved file on disk.
    from yggdrasil.storage.artifact_store import META_SUFFIX

    saved_files = [
        p for p in store.root.rglob("*")
        if p.is_file() and not p.name.endswith(META_SUFFIX)
    ]
    assert len(saved_files) == 1
    assert store.get_retention_class(saved_files[0]) == "diagnostic"
    assert arts == []
