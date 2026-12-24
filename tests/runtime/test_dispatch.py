"""Offline unit tests for the shared worker dispatch helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from yggdrasil.capabilities.retry import NonRetryableError
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.plugin import EventSpec, PluginResult, TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.workers._dispatch import (
    classify_error,
    execute_plugin,
    mark_failed_safe,
    new_id,
    persist_plugin_result,
)
from yggdrasil.storage.record_store import EventStore, RecordStore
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
    assert classify_error(ValueError("bad")) is True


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
