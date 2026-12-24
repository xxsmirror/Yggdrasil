"""Parser for the static-HTML knowledge site (lite mode).

Extracts the page's title/text into a :class:`Record` and discovers outgoing
links, emitting one ``graph`` :class:`TaskSpec` per linked page. The worker's
``dedupe_succeeded=True`` enqueue naturally prevents re-crawling already-succeeded
pages, so the mutual back-links between pages do not cause infinite loops.

All network access is done by the worker (which fetched ``raw_bytes``); this
module only parses already-acquired bytes. It MUST NOT import ``httpx``,
``sqlite3``, or any forbidden dependency.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid

from yggdrasil.contracts.plugin import EventSpec, PluginResult, TaskSpec
from yggdrasil.contracts.record import Record

PAGE_SCHEMA = "docs.page"
PAGE_VERSION = "1.0"

_LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\']', re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _strip_tags(html_text: str) -> str:
    text = re.sub(r"<script.*?</script>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _is_http(url: str) -> bool:
    return url.startswith("http://") or url.startswith("https://")


def parse(artifact, raw_bytes: bytes) -> PluginResult:
    """Parse one acquired HTML page into a record + link-discovery tasks."""
    html_text = raw_bytes.decode("utf-8", errors="replace")
    base = artifact.source_url or ""

    links: list[str] = []
    seen: set[str] = set()
    for href in _LINK_RE.findall(html_text):
        if _is_http(href) and href not in seen:
            seen.add(href)
            links.append(href)

    title_match = _TITLE_RE.search(html_text)
    title = title_match.group(1).strip() if title_match else ""
    text = _strip_tags(html_text)
    data = {"url": base, "title": title, "text": text}
    content_hash = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    record = Record(
        record_id=uuid.uuid4().hex,
        site_id=artifact.site_id,
        task_id=artifact.task_id,
        artifact_id=artifact.artifact_id,
        schema_id=PAGE_SCHEMA,
        schema_version=PAGE_VERSION,
        entity_key=base,
        content_hash=content_hash,
        data=data,
        extracted_at=artifact.fetched_at,
    )

    next_tasks = [
        TaskSpec(
            site_id=artifact.site_id,
            worker_type="graph",
            action="fetch_page",
            target_url=link,
            params={},
            idempotency_key=f"page:{link}",
            priority=50,
        )
        for link in links
    ]
    events = [
        EventSpec(
            event_type="artifact_saved",
            severity="info",
            message=f"parsed page {base}",
            metadata={"links": len(links)},
        )
    ]
    return PluginResult(records=[record], next_tasks=next_tasks, events=events)
