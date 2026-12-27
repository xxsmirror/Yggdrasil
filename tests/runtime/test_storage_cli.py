"""End-to-end tests for `ygg storage stats` and `ygg storage gc [--dry-run]`."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from yggdrasil.contracts.task import Task
from yggdrasil.runtime.cli import app
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import RecordStore
from yggdrasil.storage.task_store import TaskStore

NOW = datetime.now(UTC)


def _seed_data_dir(data_dir: Path) -> Path:
    task_store = TaskStore(data_dir / "tasks.db")
    old_ts = NOW - timedelta(days=40)
    task_store.enqueue(
        Task(
            task_id="old-1", site_id="demo_site", worker_type="watch", action="poll",
            idempotency_key="k-old", next_run_at=old_ts,
            created_at=old_ts, updated_at=old_ts,
        ),
        now=old_ts,
    )
    task_store.claim_next("watch", "w", now=old_ts)
    task_store.mark_succeeded("old-1", "w", now=old_ts)
    task_store.close()

    # Minimal RecordStore so stats has records / entity_latest tables.
    rs = RecordStore(data_dir / "records.db")
    rs.close()

    store = ArtifactStore(data_dir / "artifacts")
    art = store.save("old-snap", "demo_site", "old-1", b"payload", "image/png")
    old_path = data_dir / "artifacts" / art.storage_uri
    epoch = (NOW - timedelta(days=30)).timestamp()
    os.utime(old_path, (epoch, epoch))
    return old_path


def test_storage_stats_and_gc_cli_end_to_end(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    old_snap = _seed_data_dir(data_dir)
    runner = CliRunner()

    res_stats = runner.invoke(
        app, ["--data-dir", str(data_dir), "storage", "stats"]
    )
    assert res_stats.exit_code == 0, res_stats.output
    for token in ("db", "lake", "artifacts", "media", "records", "entity_latest"):
        assert token in res_stats.output
    assert "records by site_id:" in res_stats.output

    res_dry = runner.invoke(
        app, ["--data-dir", str(data_dir), "storage", "gc", "--dry-run"]
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "dry-run" in res_dry.output
    assert old_snap.is_file(), "dry-run must not delete snapshot files"

    ts = TaskStore(data_dir / "tasks.db")
    assert ts.get_task("old-1") is not None
    ts.close()

    res_gc = runner.invoke(
        app, ["--data-dir", str(data_dir), "storage", "gc"]
    )
    assert res_gc.exit_code == 0, res_gc.output
    assert "completed" in res_gc.output
    assert not old_snap.exists()

    ts2 = TaskStore(data_dir / "tasks.db")
    try:
        assert ts2.get_task("old-1") is None
    finally:
        ts2.close()


def test_cli_run_restores_env_and_enables_compress_inside_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.delenv("YGG_ARTIFACT_COMPRESS", raising=False)

    captured: dict[str, str | None] = {}
    import yggdrasil.runtime.cli as cli_mod

    orig_pool = cli_mod.run_worker_pool

    def fake_pool(*args: object, **kwargs: object) -> object:
        captured["env_during_run"] = os.environ.get("YGG_ARTIFACT_COMPRESS")

        class _Stats:
            processed = 0
            succeeded = 0
            failed = 0

        return _Stats()

    monkeypatch.setattr(cli_mod, "run_worker_pool", fake_pool)
    try:
        res = CliRunner().invoke(
            app, ["--data-dir", str(data_dir), "run", "--worker", "watch", "--once"]
        )
        assert res.exit_code == 0, res.output
        assert captured["env_during_run"] == "1"
        assert "YGG_ARTIFACT_COMPRESS" not in os.environ

        # Explicit user setting is respected and preserved.
        monkeypatch.setenv("YGG_ARTIFACT_COMPRESS", "0")
        res2 = CliRunner().invoke(
            app, ["--data-dir", str(data_dir), "run", "--worker", "watch", "--once"]
        )
        assert res2.exit_code == 0
        assert captured["env_during_run"] == "0"
        assert os.environ["YGG_ARTIFACT_COMPRESS"] == "0"
    finally:
        monkeypatch.setattr(cli_mod, "run_worker_pool", orig_pool)
