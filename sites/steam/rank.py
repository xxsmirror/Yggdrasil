"""Steam ranking boards: top_sellers and specials."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

from ._common import HEADERS, cents_to_cny, store_url

SCHEMA_ID = "ranking.item"
SCHEMA_VERSION = "1.0"


def _summary(item: dict, metric_value: float, original_price_cny: float, discount_percent: int) -> str:
    if item.get("free") or metric_value == 0:
        return "免费开玩"
    if discount_percent or item.get("discounted"):
        return f"¥{metric_value:.2f} (-{discount_percent}%, 原价 ¥{original_price_cny:.2f})"
    return f"¥{metric_value:.2f}"


def _tags(item: dict) -> list[str]:
    tags: list[str] = []
    if item.get("windows_available"):
        tags.append("Windows")
    if item.get("mac_available"):
        tags.append("macOS")
    if item.get("linux_available"):
        tags.append("Linux")
    if item.get("discounted"):
        tags.append("打折")
    return tags


def _parse_records(payload: dict, board: str, task, artifact_id: str | None) -> list[Record]:
    board_data = payload.get(board) or {}
    items = board_data.get("items") or []
    now = datetime.now(UTC)
    records: list[Record] = []
    seen_ids: set = set()

    for item in items:
        app_id = item.get("id")
        if app_id is None or app_id in seen_ids:
            continue
        seen_ids.add(app_id)

        final_price = item.get("final_price") or 0
        original_price = item.get("original_price")
        metric_value = cents_to_cny(final_price)
        original_price_cny = cents_to_cny(original_price if original_price is not None else final_price)
        discount_percent = item.get("discount_percent") or 0

        data = {
            "board": board,
            "rank": len(records) + 1,
            "title": item.get("name"),
            "url": store_url(app_id),
            "metric_name": "price_cny",
            "metric_value": metric_value,
            "summary": _summary(item, metric_value, original_price_cny, discount_percent),
            "tags": _tags(item),
            "extra": {
                "appid": app_id,
                "currency": item.get("currency"),
                "original_price_cny": original_price_cny,
                "discount_percent": discount_percent,
                "header_image": item.get("header_image"),
                "large_capsule_image": item.get("large_capsule_image"),
            },
        }
        content_hash = hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        records.append(
            Record(
                record_id=uuid.uuid4().hex,
                site_id=task.site_id,
                task_id=task.task_id,
                artifact_id=artifact_id,
                schema_id=SCHEMA_ID,
                schema_version=SCHEMA_VERSION,
                entity_key=f"steam:app:{app_id}",
                content_hash=content_hash,
                data=data,
                extracted_at=now,
            )
        )
    return records


def _poll_board(task, ctx, board: str) -> PluginResult:
    resp = ctx.http.get(task.target_url, headers=HEADERS)
    payload = json.loads(resp.content.decode("utf-8"))
    art = ctx.artifact_writer(
        resp.content,
        source_url=resp.url or task.target_url,
        content_type=resp.content_type or "application/json",
        http_status=resp.status_code,
    )
    records = _parse_records(payload, board, task, art.artifact_id if art else None)
    return PluginResult(artifacts=[art] if art else [], records=records)


def poll_top_sellers(task, ctx) -> PluginResult:
    return _poll_board(task, ctx, "top_sellers")


def poll_specials(task, ctx) -> PluginResult:
    return _poll_board(task, ctx, "specials")
