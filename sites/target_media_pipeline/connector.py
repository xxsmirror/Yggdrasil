"""Connector for the media-pipeline site (full mode).

Models a detail page that only *links* to heavy payloads (big PDFs / media).
The graph workshop fetches the detail page, extracts the direct file links +
their expected size/SHA-256, and dispatches one ``worker_type="media"`` task
per file. The media workshop then performs the resumable download — the two
workshops coordinate purely through the ``TaskStore`` ledger (this connector
never imports the media worker).

All network access goes through the runtime-injected ``ctx.http``; this module
MUST NOT import ``httpx``, ``sqlite3``, or any forbidden dependency.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

from yggdrasil.contracts.plugin import EventSpec, PluginResult, TaskSpec
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task

DETAIL_SCHEMA = "docs.detail"
DETAIL_VERSION = "1.0"

FILE_RE = re.compile(
    r'<a[^>]*class="download"[^>]*href="(?P<href>[^"]+)"[^>]*'
    r'data-size="(?P<size>\d+)"[^>]*data-sha256="(?P<sha>[0-9a-f]{64})"'
    r'[^>]*data-type="(?P<ctype>[^"]+)"[^>]*>(?P<title>.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)


def _build_detail_record(task: Task, files: list[dict[str, str]]) -> Record:
    data = {"url": task.target_url or "", "files": files}
    content_hash = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return Record(
        record_id=uuid.uuid4().hex,
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=None,
        schema_id=DETAIL_SCHEMA,
        schema_version=DETAIL_VERSION,
        entity_key=task.target_url or "",
        content_hash=content_hash,
        data=data,
        extracted_at=task.updated_at,
    )


def _media_spec(file: dict[str, str]) -> TaskSpec:
    return TaskSpec(
        site_id=file["site_id"],
        worker_type="media",
        action="download",
        target_url=file["href"],
        params={
            "url": file["href"],
            "content_type": file["ctype"],
            "expected_size": int(file["size"]),
            "expected_sha256": file["sha"],
            "schema_id": "media.file",
            "schema_version": "1.0",
        },
        idempotency_key=f"media:{file['href']}",
        priority=80,
    )


def run(task: Any, ctx: Any) -> PluginResult:
    """Fetch the detail page and dispatch one media download task per file."""
    resp = ctx.http.get(task.target_url or "")  # type: ignore[union-attr]
    html = resp.content.decode("utf-8", errors="replace")

    files: list[dict[str, str]] = []
    for match in FILE_RE.finditer(html):
        files.append(
            {
                "site_id": task.site_id,
                "href": match.group("href"),
                "size": match.group("size"),
                "sha": match.group("sha"),
                "ctype": match.group("ctype"),
                "title": match.group("title").strip(),
            }
        )

    detail = _build_detail_record(task, files)
    next_tasks = [_media_spec(file) for file in files]
    events = [
        EventSpec(
            event_type="artifact_saved",
            severity="info",
            message=f"detail page {task.target_url}: {len(files)} media file(s) dispatched",
            metadata={"files": len(files)},
        )
    ]
    return PluginResult(records=[detail], next_tasks=next_tasks, events=events)
