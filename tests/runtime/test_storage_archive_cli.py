"""CLI end-to-end tests for `ygg storage archive|rollup` and `storage stats` lake section."""

from __future__ import annotations

import hashlib
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from yggdrasil.contracts.record import Record
from yggdrasil.runtime.cli import app
from yggdrasil.storage.record_store import RecordStore

pytest.importorskip("pyarrow")

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def test_cli_archive_rollup_and_stats(tmp_path: Path) -> None:
    store = RecordStore(tmp_path / "records.db")
    store.save(
        Record(
            record_id="old_1", site_id="douban", task_id="t1",
            schema_id="ranking.item", schema_version="1.0", entity_key="b1",
            content_hash=hashlib.sha256(b"old_1").hexdigest(),
            data={"board": "book", "rank": 1, "metric_value": 8.8, "title": "T"},
            extracted_at=datetime(2026, 1, 5, tzinfo=UTC),
        )
    )
    store.close()

    runner = CliRunner()
    base = ["--data-dir", str(tmp_path), "storage"]

    # Dry-run archive prints preview, writes nothing.
    res_dry = runner.invoke(app, [*base, "archive", "--dry-run"])
    assert res_dry.exit_code == 0, res_dry.output
    assert "dry-run" in res_dry.output and "rows_archived=1" in res_dry.output
    assert not (tmp_path / "lake").exists()

    # Execute archive with explicit override + schema filter.
    res_arch = runner.invoke(
        app,
        [*base, "archive", "--older-than-days", "30", "--schema", "ranking.item"],
    )
    assert res_arch.exit_code == 0, res_arch.output
    assert "rows_archived=1" in res_arch.output and "hot_rows_deleted=1" in res_arch.output

    # Rollup via CLI (daily_lossless -> monthly rollup).
    res_roll = runner.invoke(app, [*base, "rollup"])
    assert res_roll.exit_code == 0, res_roll.output
    assert "monthly files=1" in res_roll.output
    res_roll_dry = runner.invoke(app, [*base, "rollup", "--dry-run"])
    assert res_roll_dry.exit_code == 0 and "dry-run" in res_roll_dry.output

    # storage stats shows lake manifest watermarks, batch count, entity & rollup sizes.
    res_stats = runner.invoke(app, [*base, "stats"])
    assert res_stats.exit_code == 0, res_stats.output
    assert "lake cold archive:" in res_stats.output
    assert "watermark ranking.item: archived_before_utc=" in res_stats.output
    assert "batches: 1" in res_stats.output
    assert "entities cards: files=1" in res_stats.output
    assert "rollups: files=1" in res_stats.output


def test_cli_storage_rejects_unsafe_schema_id_path_traversal(tmp_path: Path) -> None:
    store = RecordStore(tmp_path / "records.db")
    store.save(
        Record(
            record_id="old_1", site_id="douban", task_id="t1",
            schema_id="ranking.item", schema_version="1.0", entity_key="b1",
            content_hash=hashlib.sha256(b"old_1").hexdigest(),
            data={"board": "book", "rank": 1},
            extracted_at=datetime(2026, 1, 5, tzinfo=UTC),
        )
    )
    store.close()

    runner = CliRunner()
    for cmd in ("archive", "rollup"):
        res = runner.invoke(
            app,
            [
                "--data-dir", str(tmp_path), "storage", cmd,
                "--schema", "../evil",
            ],
        )
        assert res.exit_code == 1, res.output
        assert "Unsafe schema_id" in res.output
    assert not (tmp_path / "evil").exists()
    assert not (tmp_path.parent / "evil").exists()


def test_cli_archive_missing_pyarrow_friendly_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    runner = CliRunner()
    for cmd in ("archive", "rollup"):
        res = runner.invoke(app, ["--data-dir", str(tmp_path), "storage", cmd])
        assert res.exit_code == 1
        assert 'python -m pip install -e ".[lake]"' in res.output
