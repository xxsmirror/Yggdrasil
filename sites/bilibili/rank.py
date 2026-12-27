"""Bilibili ranking actions: poll_popular and poll_ranking."""

import hashlib
import json
import uuid
from datetime import UTC, datetime

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

from ._common import fetch_bili_json

SCHEMA_ID = "ranking.item"
SCHEMA_VERSION = "1.0"
STAT_KEYS = ("view", "danmaku", "reply", "favorite", "coin", "share", "like")


def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _build_record(item: dict, *, board: str, rank: int, task, artifact_id: str | None) -> Record:
    bvid = str(item.get("bvid") or "").strip()
    owner = item.get("owner") if isinstance(item.get("owner"), dict) else {}
    raw_stat = item.get("stat") if isinstance(item.get("stat"), dict) else {}
    stat = dict(raw_stat)
    for key in STAT_KEYS:
        stat[key] = _as_int(raw_stat.get(key), 0)

    owner_name = owner.get("name") or ""
    owner_mid = owner.get("mid")
    tname = item.get("tname") or ""
    rcmd = item.get("rcmd_reason")
    rcmd_content = ""
    if isinstance(rcmd, dict) and rcmd.get("content"):
        rcmd_content = str(rcmd["content"]).strip()

    summary = f"UP: {owner_name} | 播放 {stat['view']} · 弹幕 {stat['danmaku']} · 点赞 {stat['like']}"
    if rcmd_content:
        summary = f"{summary} · {rcmd_content}"

    tags: list[str] = []
    for tag in (tname, rcmd_content):
        if tag and tag not in tags:
            tags.append(tag)

    data = {
        "board": board,
        "rank": rank,
        "title": item.get("title") or "",
        "url": f"https://www.bilibili.com/video/{bvid}/",
        "metric_name": "view",
        "metric_value": stat["view"],
        "summary": summary,
        "tags": tags,
        "extra": {
            "bvid": bvid,
            "aid": item.get("aid"),
            "owner_name": owner_name,
            "owner_mid": owner_mid,
            "tname": tname,
            "duration": item.get("duration"),
            "pubdate": item.get("pubdate"),
            "pic": item.get("pic"),
            "rcmd_reason": rcmd,
            "stat": stat,
        },
    }
    content_hash = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return Record(
        record_id=uuid.uuid4().hex,
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=artifact_id,
        schema_id=SCHEMA_ID,
        schema_version=SCHEMA_VERSION,
        entity_key=f"bili:bv:{bvid}",
        content_hash=content_hash,
        data=data,
        extracted_at=datetime.now(UTC),
    )


def _collect(task, ctx, default_board: str) -> PluginResult:
    params = dict(task.params or {})
    board = params.get("board") or default_board
    query_params = {k: v for k, v in params.items() if k != "board"}

    payload = fetch_bili_json(ctx, task.target_url, params=query_params or None, sign_wbi=False)
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    art = ctx.artifact_writer(
        raw_bytes,
        source_url=task.target_url,
        content_type="application/json",
        http_status=200,
    )

    data_obj = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    items = data_obj.get("list")
    if not isinstance(items, list):
        items = []

    records: list[Record] = []
    seen_bvids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        bvid = str(item.get("bvid") or "").strip()
        if not bvid or bvid in seen_bvids:
            continue
        seen_bvids.add(bvid)
        records.append(
            _build_record(
                item,
                board=board,
                rank=len(records) + 1,
                task=task,
                artifact_id=art.artifact_id if art else None,
            )
        )

    return PluginResult(
        artifacts=[art] if art else [],
        records=records,
        next_tasks=[],
        events=[],
    )


def poll_popular(task, ctx) -> PluginResult:
    return _collect(task, ctx, "popular")


def poll_ranking(task, ctx) -> PluginResult:
    return _collect(task, ctx, "ranking_all")
