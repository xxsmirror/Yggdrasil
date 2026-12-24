"""RecordStore + EventStore tests."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from yggdrasil.contracts.event import Event
from yggdrasil.contracts.record import Record
from yggdrasil.storage.record_store import EventStore, RecordStore

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _record(record_id: str, *, site_id: str = "demo", entity_key: str = "k",
           extracted_at: datetime | None = None, data: dict | None = None) -> Record:
    payload = data if data is not None else {"title": record_id}
    return Record(
        record_id=record_id,
        site_id=site_id,
        task_id="task1",
        artifact_id=None,
        schema_id="docs.article",
        schema_version="1.0",
        entity_key=entity_key,
        content_hash=hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode()
        ).hexdigest(),
        data=payload,
        extracted_at=extracted_at or T0,
    )


# -- RecordStore -----------------------------------------------------------


def test_record_store_save_and_latest(tmp_path) -> None:
    rs = RecordStore(tmp_path / "records.db")
    r1 = _record("r1", extracted_at=T0)
    r2 = _record("r2", extracted_at=datetime(2026, 1, 2, tzinfo=UTC))
    rs.save(r1)
    rs.save(r2)

    latest = rs.latest("demo", "k")
    assert latest is not None and latest.record_id == "r2"
    assert rs.latest("demo", "missing") is None
    rs.close()


def test_record_store_list_by_site(tmp_path) -> None:
    rs = RecordStore(tmp_path / "records.db")
    rs.save(_record("r1", site_id="a"))
    rs.save(_record("r2", site_id="a"))
    rs.save(_record("r3", site_id="b"))
    listed = rs.list_by_site("a")
    assert {r.record_id for r in listed} == {"r1", "r2"}
    assert rs.list_by_site("zzz") == []
    rs.close()


def test_record_store_upsert_same_id(tmp_path) -> None:
    rs = RecordStore(tmp_path / "records.db")
    rs.save(_record("r1", data={"v": 1}))
    rs.save(_record("r1", data={"v": 2}))
    latest = rs.latest("demo", "k")
    assert latest is not None and latest.data == {"v": 2}
    rs.close()


# -- EventStore ------------------------------------------------------------


def test_event_store_append_and_query(tmp_path) -> None:
    es = EventStore(tmp_path / "events.db")
    e1 = Event(event_id="e1", event_type="task_created", site_id="demo",
               message="created", metadata={"k": 1}, created_at=T0)
    e2 = Event(event_id="e2", event_type="task_failed", severity="error",
               site_id="demo", task_id="t1", message="failed",
               created_at=datetime(2026, 1, 2, tzinfo=UTC))
    es.append(e1)
    es.append(e2)

    all_events = es.query()
    assert [e.event_id for e in all_events] == ["e1", "e2"]
    assert [e.event_id for e in es.query(site_id="demo")] == ["e1", "e2"]
    assert [e.event_id for e in es.query(event_type="task_failed")] == ["e2"]
    assert [e.event_id for e in es.query(task_id="t1")] == ["e2"]
    assert [e.event_id for e in es.query(severity="error")] == ["e2"]
    assert es.query(site_id="other") == []
    es.close()
