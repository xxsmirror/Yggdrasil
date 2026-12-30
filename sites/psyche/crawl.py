"""Sitemap discovery and task dispatch for Psyche."""

from __future__ import annotations

import gzip
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urlsplit

from yggdrasil.contracts.plugin import PluginResult, TaskSpec

from ._common import (
    HEADERS,
    SECTION_LABELS,
    canonicalize_url,
    entity_key,
    existing_entity_keys,
    parse_limit,
    parse_offset,
)

SITEMAP_URL = "https://assets.psyche.co/sitemaps/psyche/main.xml"

_LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.IGNORECASE)


def is_article_url(url: str) -> bool:
    """Return True for Psyche Guides/Ideas articles (videos and roots excluded)."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower()
    if host not in ("psyche.co", "www.psyche.co"):
        return False
    parts = [part for part in parsed.path.split("/") if part]
    return len(parts) == 2 and parts[0].lower() in SECTION_LABELS


def _decode_sitemap(content: bytes) -> str:
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    return content.decode("utf-8", errors="ignore")


def parse_sitemap_articles(xml_text: str) -> list[dict[str, Any]]:
    """Extract ordered, deduplicated Guides/Ideas entries from a sitemap XML."""
    locs: list[str] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        locs = [match.strip() for match in _LOC_RE.findall(xml_text)]
    else:
        for element in root.iter():
            tag = element.tag.rsplit("}", 1)[-1]
            if tag != "url":
                continue
            for child in element:
                if child.tag.rsplit("}", 1)[-1] == "loc" and child.text and child.text.strip():
                    locs.append(child.text.strip())

    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for loc in locs:
        if not is_article_url(loc):
            continue
        canonical = canonicalize_url(loc)
        if canonical in seen:
            continue
        seen.add(canonical)
        results.append({"url": canonical})
    return results


def discover_articles(task: Any, ctx: Any) -> list[dict[str, Any]]:
    """Fetch and parse the public sitemap XML into ordered article entries."""
    url = task.target_url or SITEMAP_URL
    resp = ctx.http.get(url, impersonate="chrome", headers=dict(HEADERS))
    if resp.status_code >= 400:
        raise RuntimeError(f"psyche sitemap request failed: HTTP {resp.status_code} for {url}")
    return parse_sitemap_articles(_decode_sitemap(resp.content))


def crawl(task: Any, ctx: Any) -> PluginResult:
    """Dispatch up to ``payload.limit`` new articles; page only on leftover quota."""
    limit = parse_limit(task.params.get("limit"))
    offset = parse_offset(task.params.get("offset"))
    existing = existing_entity_keys(task)
    articles = discover_articles(task, ctx)
    page = articles[offset : offset + limit]

    specs: list[TaskSpec] = []
    newly_enqueued = 0
    for item in page:
        url = item["url"]
        key = entity_key(task.site_id, url)
        if key in existing:
            continue
        specs.append(
            TaskSpec(
                site_id=task.site_id,
                worker_type="graph",
                action="fetch_article",
                target_url=url,
                params={"entity_key": key},
                idempotency_key=key,
                priority=40,
            )
        )
        newly_enqueued += 1
        if newly_enqueued >= limit:
            break

    remaining_limit = limit - newly_enqueued
    next_offset = offset + len(page)
    if remaining_limit > 0 and next_offset < len(articles):
        specs.append(
            TaskSpec(
                site_id=task.site_id,
                worker_type="graph",
                action="crawl",
                params={"offset": next_offset, "limit": remaining_limit},
                idempotency_key=(
                    f"{task.site_id}:crawl:offset:{next_offset}:"
                    f"limit:{remaining_limit}:{task.task_id}"
                ),
                priority=45,
            )
        )
    return PluginResult(next_tasks=specs)
