"""Controlled task purge: dry-run default and precise --apply deletion."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from typer.testing import CliRunner

from yggdrasil.contracts.task import Task
from yggdrasil.runtime.cli import app
from yggdrasil.storage.task_store import TaskStore

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _task(
    task_id: str,
    *,
    site_id: str,
    worker_type: str = "graph",
    action: str = "fetch_entity",
    priority: int = 50,
) -> Task:
    return Task(
        task_id=task_id,
        site_id=site_id,
        worker_type=worker_type,  # type: ignore[arg-type]
        action=action,
        params={},
        idempotency_key=f"idem-{task_id}",
        priority=priority,
        next_run_at=T0,
        created_at=T0,
        updated_at=T0,
    )


def _seed(data_dir: Path) -> None:
    store = TaskStore(data_dir / "tasks.db")
    try:
        for task in (
            _task("a1", site_id="alpha"),
            _task("a2", site_id="alpha"),
            _task("a3", site_id="alpha", worker_type="watch", action="poll"),
            _task("b1", site_id="beta"),
            _task("c1", site_id="gamma", priority=0),
        ):
            store.enqueue(task, now=T0)
        # Mark c1 succeeded via a real lease transition.
        claimed = store.claim_next("graph", "owner-1", now=T0)
        assert claimed is not None
        store.mark_succeeded(claimed.task_id, "owner-1", now=T0)
    finally:
        store.close()


def test_tasks_purge_dry_run_is_default_and_deletes_nothing(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _seed(data_dir)
    runner = CliRunner()

    res = runner.invoke(
        app,
        [
            "--data-dir", str(data_dir),
            "tasks", "purge",
            "--status", "pending",
            "--worker", "graph",
            "--action", "fetch_entity",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "dry-run" in res.output
    assert "site_id=alpha" in res.output
    assert "site_id=beta" in res.output
    assert "total matched: 3" in res.output

    store = TaskStore(data_dir / "tasks.db")
    try:
        assert store.count_all() == 5
        assert store.count_by_status("pending") == 4
        assert store.count_by_status("succeeded") == 1
    finally:
        store.close()


def test_tasks_purge_apply_deletes_only_matching_rows(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _seed(data_dir)
    runner = CliRunner()

    res = runner.invoke(
        app,
        [
            "--data-dir", str(data_dir),
            "tasks", "purge",
            "--status", "pending",
            "--worker", "graph",
            "--action", "fetch_entity",
            "--site", "alpha",
            "--apply",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "deleted 2 task(s)" in res.output

    store = TaskStore(data_dir / "tasks.db")
    try:
        remaining = {t.task_id for t in store.list_tasks(limit=100)}
        assert remaining == {"a3", "b1", "c1"}
        assert store.count_all() == 3
    finally:
        store.close()

    # Group preview helper reflects the remaining pending graph tasks.
    store = TaskStore(data_dir / "tasks.db")
    try:
        groups = store.count_purge_groups(status="pending", worker_type="graph")
        assert [(g.site_id, g.action, g.status, g.count) for g in groups] == [
            ("beta", "fetch_entity", "pending", 1)
        ]
    finally:
        store.close()
