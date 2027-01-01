"""Offline tests for L9 environment-driven runtime configuration."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from yggdrasil.contracts.config import (
    configure_logging,
    default_base_delay_seconds,
    default_lease_ttl_seconds,
    default_log_level,
    default_max_delay_seconds,
)
from yggdrasil.contracts.task import Task
from yggdrasil.storage.task_store import TaskStore

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_ENV_KEYS = (
    "YGG_LOG_LEVEL",
    "YGG_DEFAULT_LEASE_TTL",
    "YGG_DEFAULT_BASE_DELAY",
    "YGG_DEFAULT_MAX_DELAY",
)


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_config_defaults_match_legacy_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    assert default_log_level() == "INFO"
    assert default_lease_ttl_seconds() == 60
    assert default_base_delay_seconds() == 30
    assert default_max_delay_seconds() == 3600


def test_config_reads_env_and_falls_back_on_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YGG_LOG_LEVEL", "debug")
    monkeypatch.setenv("YGG_DEFAULT_LEASE_TTL", "120")
    monkeypatch.setenv("YGG_DEFAULT_BASE_DELAY", "7")
    monkeypatch.setenv("YGG_DEFAULT_MAX_DELAY", "90")
    assert default_log_level() == "DEBUG"
    assert default_lease_ttl_seconds() == 120
    assert default_base_delay_seconds() == 7
    assert default_max_delay_seconds() == 90

    monkeypatch.setenv("YGG_LOG_LEVEL", "verbose")
    monkeypatch.setenv("YGG_DEFAULT_LEASE_TTL", "not-an-int")
    monkeypatch.setenv("YGG_DEFAULT_BASE_DELAY", "-1")
    monkeypatch.setenv("YGG_DEFAULT_MAX_DELAY", "-5")
    assert default_log_level() == "INFO"
    assert default_lease_ttl_seconds() == 60
    assert default_base_delay_seconds() == 30
    assert default_max_delay_seconds() == 3600


def test_configure_logging_applies_ygg_log_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = logging.getLogger("yggdrasil")
    previous = logger.level
    try:
        monkeypatch.setenv("YGG_LOG_LEVEL", "DEBUG")
        configure_logging()
        assert logger.level == logging.DEBUG
        monkeypatch.setenv("YGG_LOG_LEVEL", "WARNING")
        configure_logging()
        assert logger.level == logging.WARNING
    finally:
        logger.setLevel(previous)


def _task(task_id: str) -> Task:
    return Task(
        task_id=task_id,
        site_id="demo",
        worker_type="watch",
        action="poll",
        idempotency_key=task_id,
        priority=10,
        max_attempts=5,
        next_run_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


def test_task_store_claim_next_and_mark_failed_use_env_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("YGG_DEFAULT_LEASE_TTL", "123")
    monkeypatch.setenv("YGG_DEFAULT_BASE_DELAY", "10")
    monkeypatch.setenv("YGG_DEFAULT_MAX_DELAY", "15")
    store = TaskStore(tmp_path / "tasks.db")
    try:
        store.enqueue(_task("t1"), now=NOW)
        claimed = store.claim_next("watch", "w1", now=NOW)
        assert claimed is not None and claimed.lease_expires_at == NOW + timedelta(seconds=123)
        store.mark_failed("t1", "w1", "boom", retryable=True, now=NOW)
        failed = store.get_task("t1")
        assert failed is not None and failed.status == "retry_wait"
        assert failed.next_run_at == NOW + timedelta(seconds=10)

        # Max delay clamps exponential backoff.
        monkeypatch.setenv("YGG_DEFAULT_BASE_DELAY", "100")
        monkeypatch.setenv("YGG_DEFAULT_MAX_DELAY", "5")
        store.enqueue(_task("t2"), now=NOW)
        store.claim_next("watch", "w2", now=NOW)
        store.mark_failed("t2", "w2", "boom", retryable=True, now=NOW)
        clamped = store.get_task("t2")
        assert clamped is not None and clamped.next_run_at == NOW + timedelta(seconds=5)
    finally:
        store.close()
