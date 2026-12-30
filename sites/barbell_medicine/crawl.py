"""Listing discovery and task dispatch for Barbell Medicine."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any
from urllib.parse import urlsplit

from yggdrasil.contracts.plugin import PluginResult, TaskSpec

from ._common import (
    HEADERS,
    canonicalize_url,
    entity_key,
    existing_entity_keys,
    normalize_published_at,
    parse_limit,
    parse_offset,
)

WP_POSTS_URL = "https://www.barbellmedicine.com/wp-json/wp/v2/posts"
PER_PAGE = 100
MAX_LISTING_PAGES = 50
FIELDS = "id,date,date_gmt,link,slug,title,categories"

_EXCLUDED_PATH_MARKERS = (
    "/blog/category/",
    "/blog/tag/",
    "/blog/author/",
    "/blog/page/",
    "/blog/feed",
)


def _header(headers: Any, name: str) -> str | None:
    wanted = name.lower()
    for key, value in dict(headers or {}).items():
        if str(key).lower() == wanted:
            return str(value)
    return None


def posts_page_url(base_url: str, page: int, per_page: int = PER_PAGE) -> str:
    """Build the WP REST posts listing URL for one page."""
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}per_page={per_page}&page={page}&_fields={FIELDS}"


def is_article_url(url: str) -> bool:
    """Return True for Barbell Medicine blog article URLs."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower()
    if host not in ("www.barbellmedicine.com", "barbellmedicine.com"):
        return False
    path = parsed.path
    lower = path.lower()
    if not lower.startswith("/blog/"):
        return False
    if any(marker in lower for marker in _EXCLUDED_PATH_MARKERS):
        return False
    if lower.rstrip("/") == "/blog":
        return False
    return len([part for part in path.split("/") if part]) >= 2


def _rendered_text(value: Any) -> str:
    if isinstance(value, dict):
        raw = value.get("rendered")
    else:
        raw = value
    if not isinstance(raw, str):
        return ""
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", "", raw))).strip()


def parse_posts_page(payload: Any) -> list[dict[str, Any]]:
    """Extract ordered, filtered article entries from one WP REST response page."""
    if not isinstance(payload, list):
        raise ValueError("barbell_medicine WP REST response must be a JSON list")
    results: list[dict[str, Any]] = []
    for post in payload:
        if not isinstance(post, dict):
            continue
        link = post.get("link")
        if not isinstance(link, str) or not link.strip():
            continue
        if not is_article_url(link):
            continue
        canonical = canonicalize_url(link)
        results.append(
            {
                "url": canonical,
                "title": _rendered_text(post.get("title")) or None,
                "published_at": normalize_published_at(post.get("date_gmt") or post.get("date")),
                "slug": post.get("slug") if isinstance(post.get("slug"), str) else "",
                "id": post.get("id"),
            }
        )
    return results


def discover_articles(task: Any, ctx: Any) -> list[dict[str, Any]]:
    """Page through the public WP REST posts endpoint with dedupe."""
    base_url = task.target_url or WP_POSTS_URL
    seen: set[str] = set()
    articles: list[dict[str, Any]] = []
    total_pages: int | None = None
    page = 1
    while page <= MAX_LISTING_PAGES:
        url = posts_page_url(base_url, page)
        resp = ctx.http.get(url, impersonate="chrome", headers=dict(HEADERS))
        if page > 1 and resp.status_code == 400:
            break  # WP returns 400 when a page number is out of range.
        if resp.status_code >= 400:
            raise RuntimeError(f"barbell_medicine posts API failed: HTTP {resp.status_code} for {url}")
        try:
            payload = json.loads(resp.content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"barbell_medicine posts API returned invalid JSON: {exc}") from exc
        if not isinstance(payload, list):
            raise ValueError("barbell_medicine posts API response must be a JSON list")
        if not payload:
            break
        if total_pages is None:
            raw_total = _header(resp.headers, "x-wp-totalpages")
            if raw_total and raw_total.strip().isdigit():
                total_pages = int(raw_total.strip())
        for item in parse_posts_page(payload):
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            articles.append(item)
        if total_pages is not None:
            if page >= total_pages:
                break
        elif len(payload) < PER_PAGE:
            break
        page += 1
    return articles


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
                params={
                    "entity_key": key,
                    "published_at": item.get("published_at"),
                    "slug": item.get("slug") or "",
                },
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
