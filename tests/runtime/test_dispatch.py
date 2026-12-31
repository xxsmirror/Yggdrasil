"""Offline unit tests for the shared worker dispatch helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from yggdrasil.capabilities.retry import CircuitOpenError, NonRetryableError
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.errors import ContractViolationError, LeaseOwnershipError
from yggdrasil.contracts.plugin import EventSpec, PluginResult, TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers._dispatch import (
    MAX_NEXT_TASKS_PER_EXECUTION,
    LeaseHeartbeat,
    classify_error,
    execute_plugin,
    mark_failed_safe,
    new_id,
    persist_plugin_result,
)
from yggdrasil.storage.record_store import (
    MAX_ERROR_MESSAGE_CHARS,
    MAX_METADATA_STRING_CHARS,
    REDACTED_VALUE,
    EventStore,
    RecordStore,
)
from yggdrasil.storage.task_store import TaskStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _task(site_id: str = "s") -> Task:
    return Task(
        task_id="t1",
        site_id=site_id,
        worker_type="graph",
        action="fetch_page",
        target_url="https://site.test/page1",
        params={},
        idempotency_key="k1",
        priority=50,
        next_run_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


def test_execute_plugin_lite_calls_parser() -> None:
    calls: dict[str, object] = {}
    import types

    def parser(artifact: Artifact, raw_bytes: bytes) -> PluginResult:
        calls["artifact"] = artifact
        calls["raw"] = raw_bytes
        return PluginResult()

    parser_module = types.SimpleNamespace(parse=parser)
    ctx = object()
    artifact = Artifact(
        artifact_id="a1",
        site_id="s",
        task_id="t1",
        content_type="text/html",
        content_hash="x" * 64,
        byte_size=3,
        storage_uri="s/2026-01-01/xx/a1.html",
        fetched_at=NOW,
    )
    result = execute_plugin(
        "lite", task=_task(), ctx=ctx, parser=parser_module, connector=None,
        artifact=artifact, raw_bytes=b"abc",
    )
    assert calls["raw"] == b"abc"
    assert result.artifacts == []


def test_execute_plugin_full_calls_connector() -> None:
    seen: dict[str, object] = {}
    import types

    def connector(task: Task, ctx: object) -> PluginResult:
        seen["task"] = task
        seen["ctx"] = ctx
        return PluginResult()

    connector_module = types.SimpleNamespace(run=connector)
    result = execute_plugin(
        "full", task=_task(), ctx=object(), parser=None, connector=connector_module
    )
    assert seen["task"].task_id == "t1"
    assert result.records == []


def test_execute_plugin_unknown_mode_raises(tmp_path: Path) -> None:
    import pytest

    from yggdrasil.contracts.errors import ContractViolationError

    with pytest.raises(ContractViolationError):
        execute_plugin("bogus", task=_task(), ctx=object(), parser=None, connector=None)


def test_persist_saves_records_tasks_events(tmp_path: Path) -> None:
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    try:
        task = _task()
        record = Record(
            record_id="r1", site_id="s", task_id="t1", schema_id="docs.page",
            schema_version="1.0", entity_key="https://site.test/page1",
            content_hash="h" * 64, data={"url": "x"}, extracted_at=NOW,
        )
        result = PluginResult(
            records=[record],
            next_tasks=[
                TaskSpec(
                    site_id="s", worker_type="graph", action="fetch_page",
                    target_url="https://site.test/page2",
                    idempotency_key="page:https://site.test/page2", priority=50,
                )
            ],
            events=[EventSpec(event_type="artifact_saved", message="saved")],
        )
        persist_plugin_result(
            result, task=task, task_store=task_store, record_store=record_store,
            event_store=event_store, now=NOW,
        )
        assert len(record_store.list_by_site("s")) == 1
        enqueued = task_store.list_tasks()
        assert len(enqueued) == 1
        assert enqueued[0].worker_type == "graph"
        assert enqueued[0].parent_task_id == "t1"
        assert len(event_store.query()) == 1
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_classify_error() -> None:
    assert classify_error(NonRetryableError("404")) is False
    assert classify_error(RuntimeError("boom")) is True
    # M7: programming/contract bugs are dead-lettered immediately, not retried.
    assert classify_error(ValueError("bad")) is False
    assert classify_error(TypeError("bad")) is False
    assert classify_error(KeyError("bad")) is False
    assert classify_error(AttributeError("bad")) is False
    assert classify_error(NameError("bad")) is False
    assert classify_error(ImportError("bad")) is False
    assert classify_error(ContractViolationError("bad")) is False
    assert classify_error(LeaseOwnershipError("lease lost")) is False
    # CircuitOpenError is a controlled backoff signal, not a crash.
    assert classify_error(CircuitOpenError("open")) is True


def test_mark_failed_safe_records_non_retryable(tmp_path: Path) -> None:
    task_store = TaskStore(tmp_path / "tasks.db")
    try:
        task_store.enqueue(_task(), now=NOW)
        claimed = task_store.claim_next("graph", "w1", now=NOW)
        assert claimed is not None
        mark_failed_safe(task_store, claimed, "w1", NonRetryableError("404"), now=NOW)
        assert task_store.get_task(claimed.task_id).status == "dead_letter"
    finally:
        task_store.close()


def test_new_id_unique() -> None:
    a, b = new_id(), new_id()
    assert a and b and a != b


def test_mark_failed_safe_swallows_lease_ownership_error(tmp_path: Path) -> None:
    """H1: a stolen lease must never raise out of mark_failed_safe."""
    task_store = TaskStore(tmp_path / "tasks.db")
    try:
        task_store.enqueue(_task(), now=NOW)
        claimed = task_store.claim_next("graph", "w1", now=NOW)
        assert claimed is not None
        # Wrong owner -> TaskStore fences with LeaseOwnershipError; must be caught.
        mark_failed_safe(task_store, claimed, "other-owner", RuntimeError("boom"), now=NOW)
        task = task_store.get_task(claimed.task_id)
        assert task.status == "leased"
        assert task.lease_owner == "w1"
    finally:
        task_store.close()


def test_mark_failed_safe_redacts_and_truncates_last_error(tmp_path: Path) -> None:
    """M8: last_error masks headers/query secrets and caps snippet length."""
    task_store = TaskStore(tmp_path / "tasks.db")
    try:
        task_store.enqueue(_task(), now=NOW)
        claimed = task_store.claim_next("graph", "w1", now=NOW)
        assert claimed is not None
        raw = (
            "Authorization: Bearer supersecret\n"
            "Cookie: sid=abc123\n"
            "GET https://site.test/api?token=tok999&page=2\n"
            "body=" + "x" * 2000
        )
        mark_failed_safe(task_store, claimed, "w1", RuntimeError(raw), now=NOW)
        last_error = task_store.get_task(claimed.task_id).last_error or ""
        assert "supersecret" not in last_error
        assert "abc123" not in last_error
        assert "tok999" not in last_error
        assert "page=2" in last_error
        assert len(last_error) <= MAX_ERROR_MESSAGE_CHARS
        assert last_error.endswith("...[truncated]")
    finally:
        task_store.close()


def test_event_metadata_and_message_are_sanitized_at_persistence(tmp_path: Path) -> None:
    """M8: EventStore.append redacts sensitive metadata/message before disk."""
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    try:
        task = _task()
        event = EventSpec(
            event_type="artifact_saved",
            message="Authorization: Bearer topsecret failed",
            metadata={
                "authorization": "Bearer abc",
                "token": "tok-123",
                "nested": {"password": "p@ss", "ok": "visible"},
                "url": "https://site.test/x?access_token=abc&page=1",
                "body": "y" * 2000,
                "entity_key": "keep-me",
            },
        )
        persist_plugin_result(
            PluginResult(events=[event]),
            task=task,
            task_store=task_store,
            record_store=record_store,
            event_store=event_store,
            now=NOW,
        )
        stored = event_store.query()[0]
        assert "topsecret" not in stored.message
        assert REDACTED_VALUE in stored.message
        meta = stored.metadata
        assert meta["authorization"] == REDACTED_VALUE
        assert meta["token"] == REDACTED_VALUE
        assert meta["nested"]["password"] == REDACTED_VALUE
        assert meta["nested"]["ok"] == "visible"
        assert "access_token=abc" not in meta["url"]
        assert "page=1" in meta["url"]
        assert len(meta["body"]) <= MAX_METADATA_STRING_CHARS
        assert meta["body"].endswith("...[truncated]")
        assert meta["entity_key"] == "keep-me"
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_persist_rejects_cross_site_next_task(tmp_path: Path) -> None:
    """L4: derived tasks must stay in the parent task's site namespace."""
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    try:
        spec = TaskSpec(
            site_id="other_site",
            worker_type="graph",
            action="fetch_page",
            target_url="https://evil.test/",
            idempotency_key="evil",
            priority=50,
        )
        with pytest.raises(ContractViolationError):
            persist_plugin_result(
                PluginResult(next_tasks=[spec]),
                task=_task("s"),
                task_store=task_store,
                record_store=record_store,
                event_store=event_store,
                now=NOW,
            )
        assert task_store.count_all() == 0
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_persist_rejects_runaway_next_tasks(tmp_path: Path) -> None:
    """L4: a single execution cannot derive an unbounded fan-out."""
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    try:
        specs = [
            TaskSpec(
                site_id="s",
                worker_type="graph",
                action="fetch_page",
                target_url=f"https://site.test/{i}",
                idempotency_key=f"page-{i}",
                priority=50,
            )
            for i in range(MAX_NEXT_TASKS_PER_EXECUTION + 1)
        ]
        with pytest.raises(ContractViolationError):
            persist_plugin_result(
                PluginResult(next_tasks=specs),
                task=_task("s"),
                task_store=task_store,
                record_store=record_store,
                event_store=event_store,
                now=NOW,
            )
        assert task_store.count_all() == 0
    finally:
        task_store.close()
        record_store.close()
        event_store.close()


def test_lease_heartbeat_renews_and_flags_lost_ownership(tmp_path: Path) -> None:
    """H1: shared heartbeat renews leases and stops cleanly on lost ownership."""
    task_store = TaskStore(tmp_path / "tasks.db")
    try:
        task_store.enqueue(_task(), now=NOW)
        claimed = task_store.claim_next("graph", "w1", now=NOW)
        assert claimed is not None
        initial_expiry = claimed.lease_expires_at
        heartbeat = LeaseHeartbeat(
            task_store,
            claimed,
            "w1",
            extend_seconds=60,
            interval_seconds=0.01,
            clock=lambda: NOW + timedelta(seconds=10),
        )
        assert heartbeat._renew_once(task_store) is True
        refreshed = task_store.get_task(claimed.task_id)
        assert refreshed.lease_expires_at is not None
        assert initial_expiry is not None
        assert refreshed.lease_expires_at > initial_expiry
        assert heartbeat.lost_ownership is False

        # Once the task is no longer leased, renewal is fenced cleanly.
        task_store.mark_succeeded(claimed.task_id, "w1", now=NOW)
        assert heartbeat._renew_once(task_store) is False
        assert heartbeat.lost_ownership is True
        heartbeat.stop()
    finally:
        task_store.close()
