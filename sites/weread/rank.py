"""WeRead ranking boards: poll_rising and poll_all."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

from ._common import (
    BOARD_LABELS,
    DEFAULT_URLS,
    HEADERS,
    build_book_url,
    build_summary,
    build_tags,
    rating_to_pct,
)

SCHEMA_ID = "ranking.item"
SCHEMA_VERSION = "1.0"


def poll_rising(task: Any, ctx: Any) -> PluginResult:
    return _collect(task, ctx, "rising")


def poll_all(task: Any, ctx: Any) -> PluginResult:
    return _collect(task, ctx, "all")


def _collect(task: Any, ctx: Any, board: str) -> PluginResult:
    url = task.target_url or DEFAULT_URLS[board]
    resp = ctx.http.get(url, impersonate="chrome", headers=dict(HEADERS))

    art = None
    if resp.content:
        art = ctx.artifact_writer(
            resp.content,
            source_url=resp.url or url,
            content_type=resp.content_type or "application/json",
            http_status=resp.status_code,
        )

    if resp.status_code >= 400:
        raise RuntimeError(
            f"weread {board} request failed: HTTP {resp.status_code} for {url}"
        )

    try:
        payload = json.loads(resp.content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"weread {board} response is not valid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise ValueError(f"weread {board} response JSON must be an object")

    err_code = payload.get("errCode")
    if err_code is not None and err_code != 0:
        raise RuntimeError(
            f"weread {board} API error: errCode={err_code}, "
            f"errMsg={payload.get('errMsg')!r}"
        )

    books = payload.get("books") or []
    if not isinstance(books, list):
        raise ValueError(f"weread {board} response 'books' must be a list")

    board_label = BOARD_LABELS.get(board, board)
    now = datetime.now(UTC)
    records: list[Record] = []
    seen_keys: set[str] = set()

    for item in books:
        if not isinstance(item, dict):
            continue
        book_info = item.get("bookInfo")
        if not isinstance(book_info, dict):
            continue
        book_id = book_info.get("bookId")
        if book_id is None or book_id == "":
            continue

        entity_key = f"weread:book:{book_id}"
        if entity_key in seen_keys:
            continue
        seen_keys.add(entity_key)

        title = book_info.get("title") or ""
        author = book_info.get("author")
        new_rating = book_info.get("newRating")
        rating_pct = rating_to_pct(new_rating)
        reading_count = item.get("readingCount")
        category = book_info.get("category")
        intro = book_info.get("intro")
        if isinstance(intro, str):
            intro = intro[:200]

        data = {
            "board": board,
            "rank": len(records) + 1,
            "title": title,
            "url": build_book_url(book_info, item, title),
            "metric_name": "recommend_pct",
            "metric_value": rating_pct,
            "summary": build_summary(author, rating_pct, reading_count),
            "tags": build_tags(category, board_label),
            "extra": {
                "book_id": book_id,
                "author": author,
                "translator": book_info.get("translator"),
                "publisher": book_info.get("publisher"),
                "publish_time": book_info.get("publishTime"),
                "category": category,
                "cover": book_info.get("cover"),
                "reading_count": reading_count,
                "new_rating": new_rating,
                "new_rating_count": book_info.get("newRatingCount"),
                "intro": intro,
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
                artifact_id=art.artifact_id if art else None,
                schema_id=SCHEMA_ID,
                schema_version=SCHEMA_VERSION,
                entity_key=entity_key,
                content_hash=content_hash,
                data=data,
                extracted_at=now,
            )
        )

    return PluginResult(
        artifacts=[art] if art is not None else [],
        records=records,
        next_tasks=[],
        events=[],
    )
