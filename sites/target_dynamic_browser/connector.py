"""Connector for the dynamic-browser knowledge site (full mode).

Models a site whose complete item list only exists after JavaScript renders
the DOM *and* the user clicks a "load more" button: the first paint shows a
few items, clicking ``#load-more`` appends the rest. The connector drives
the runtime-injected ``ctx.browser`` capability (open → wait → click →
read rendered HTML) and NEVER imports ``playwright`` itself — all browser
access goes through ``ctx`` per ``docs/rules/10-architecture.md``.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

from yggdrasil.contracts.plugin import EventSpec, PluginResult
from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task

PAGE_SCHEMA = "docs.page"
PAGE_VERSION = "1.0"

ITEM_RE = re.compile(
    r'<li[^>]*class="item"[^>]*data-id="(?P<id>[^"]+)"[^>]*>\s*'
    r'<a[^>]*href="(?P<href>[^"]+)"[^>]*>(?P<title>.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)


def _build_record(item: dict[str, str], task: Task) -> Record:
    data = {"id": item["id"], "url": item["href"], "title": item["title"]}
    content_hash = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return Record(
        record_id=uuid.uuid4().hex,
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=None,
        schema_id=PAGE_SCHEMA,
        schema_version=PAGE_VERSION,
        entity_key=item["id"],
        content_hash=content_hash,
        data=data,
        extracted_at=task.updated_at,
    )


def run(task: Any, ctx: Any) -> PluginResult:
    """Render the page, click "load more", and extract every item."""
    browser = ctx.browser
    page = browser.open_page(task.target_url or "")
    try:
        # Wait for the initial render, then demand the complete list.
        page.wait_for_selector("#items")
        page.click("#load-more")
        html = page.html
    finally:
        page.close()

    items = [
        {"id": m.group("id"), "href": m.group("href"), "title": m.group("title").strip()}
        for m in ITEM_RE.finditer(html)
    ]
    records = [_build_record(item, task) for item in items]
    events = [
        EventSpec(
            event_type="artifact_saved",
            severity="info",
            message=f"rendered page {task.target_url}: {len(records)} item(s)",
            metadata={"items": len(records), "clicked": "#load-more"},
        )
    ]
    return PluginResult(records=records, events=events)
