"""Connector for the paginated JSON ranking API (full mode).

Drives ``ctx.http`` to walk a ``next_cursor``-paginated JSON endpoint, building
one :class:`Record` per item. All network access goes through the runtime-injected
``ctx`` (never ``httpx``/``sqlite3`` directly). The returned records feed the
watch worker's diffing: round 1 (all new) -> all ``diff_detected``; round 2
(unchanged) -> none; round 3 (one item changed) -> exactly one diff + a derived
graph task.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

ITEM_SCHEMA = "api.item"
ITEM_VERSION = "1.0"


def _build_record(item: dict[str, Any], task: Any) -> Record:
    entity_key = str(item["id"])
    data = {
        "id": entity_key,
        "value": item.get("value"),
        "url": item.get("url"),
    }
    content_hash = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return Record(
        record_id=uuid.uuid4().hex,
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=None,
        schema_id=ITEM_SCHEMA,
        schema_version=ITEM_VERSION,
        entity_key=entity_key,
        content_hash=content_hash,
        data=data,
        extracted_at=datetime.now(UTC),
    )


def run(task: Any, ctx: Any) -> PluginResult:
    """Fetch every page of the ranking API and return one record per item."""
    base_url = task.target_url or ""
    cursor: str | None = None
    records: list[Record] = []
    pages = 0
    while True:
        params = {"cursor": cursor} if cursor else None
        resp = ctx.http.get(base_url, params=params)  # type: ignore[union-attr]
        payload = json.loads(resp.content.decode("utf-8", errors="replace"))
        for item in payload.get("items", []):
            records.append(_build_record(item, task))
        pages += 1
        cursor = payload.get("next_cursor")
        if not cursor:
            break

    from yggdrasil.contracts.plugin import EventSpec

    events = [
        EventSpec(
            event_type="artifact_saved",
            severity="info",
            message=f"fetched {pages} page(s), {len(records)} item(s)",
            metadata={"pages": pages, "items": len(records)},
        )
    ]
    return PluginResult(records=records, events=events)
