"""Full plugin for Hacker News top/best story rankings via the Firebase API."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

SCHEMA_ID = "ranking.item"
SCHEMA_VERSION = "1.0"
API_BASE = "https://hacker-news.firebaseio.com/v0"
BOARDS = ("top", "best")
DEFAULT_LIMIT = 30
MAX_LIMIT = 100


def _load_json(response) -> object:
    try:
        return json.loads(response.content.decode("utf-8", errors="ignore"))
    except (ValueError, UnicodeDecodeError):
        return None


def _make_record(task, entity_key: str, data: dict, at: datetime) -> Record:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    content_hash = hashlib.sha256(canonical).hexdigest()
    return Record(
        record_id=f"{task.site_id}:{entity_key}:{content_hash[:16]}",
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=None,
        schema_id=SCHEMA_ID,
        schema_version=SCHEMA_VERSION,
        entity_key=entity_key,
        content_hash=content_hash,
        data=data,
        extracted_at=at,
    )


def run(task, ctx) -> PluginResult:
    """Fetch story IDs then individual item JSON through the gated ctx.http."""
    params = dict(task.params or {})
    board = str(params.get("board", "top"))
    if board not in BOARDS:
        raise ValueError(f"unsupported Hacker News board: {board}")
    limit = max(0, min(int(params.get("limit", DEFAULT_LIMIT)), MAX_LIMIT))

    id_response = ctx.http.get(f"{API_BASE}/{board}stories.json")
    story_ids = _load_json(id_response)
    if not isinstance(story_ids, list):
        story_ids = []

    now = datetime.now(UTC)
    records: list[Record] = []
    seen: set[str] = set()

    for raw_id in story_ids[:limit]:
        try:
            item_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        item = _load_json(ctx.http.get(f"{API_BASE}/item/{item_id}.json"))
        if not isinstance(item, dict) or item.get("deleted") or item.get("dead"):
            continue
        entity_key = f"hn:{board}:{item_id}"
        if entity_key in seen:
            continue
        seen.add(entity_key)

        title = str(item.get("title") or "").strip()
        external_url = str(item.get("url") or "").strip()
        url = external_url or f"https://news.ycombinator.com/item?id={item_id}"
        score = int(item.get("score") or 0)
        text = re.sub(r"<[^>]+>", " ", str(item.get("text") or ""))
        summary = re.sub(r"\s+", " ", text).strip()

        data = {
            "board": board,
            "rank": len(records) + 1,
            "title": title,
            "url": url,
            "metric_name": "points",
            "metric_value": score,
            "summary": summary,
            "tags": ["hackernews", board],
            "extra": {
                "by": str(item.get("by") or ""),
                "descendants": int(item.get("descendants") or 0),
                "hn_time": item.get("time"),
            },
        }
        records.append(_make_record(task, entity_key, data, now))

    return PluginResult(records=records)
