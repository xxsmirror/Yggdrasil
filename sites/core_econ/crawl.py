"""Table-of-contents discovery and task dispatch for CORE Econ."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

from yggdrasil.contracts.plugin import PluginResult, TaskSpec

from ._common import (
    HEADERS,
    canonicalize_url,
    entity_key,
    existing_entity_keys,
    find_all,
    find_first,
    is_article_url,
    node_text,
    parse_html,
    parse_limit,
    parse_offset,
)

BOOKS = (
    {
        "book_id": "microeconomics",
        "book_title": "The Economy 2.0: Microeconomics",
        "toc_url": (
            "https://books.core-econ.org/the-economy/microeconomics/0-3-contents.html"
        ),
    },
    {
        "book_id": "macroeconomics",
        "book_title": "The Economy 2.0: Macroeconomics",
        "toc_url": (
            "https://books.core-econ.org/the-economy/macroeconomics/0-3-contents.html"
        ),
    },
)

_UNIT_TITLE_RE = re.compile(r"^(\d+)\s*[—–-]\s*(.+)$")


def normalize_unit_title(text: str) -> str:
    """Normalize ``1—Title`` TOC labels to ``Unit 1: Title``."""
    cleaned = text.strip()
    match = _UNIT_TITLE_RE.match(cleaned)
    if match:
        return f"Unit {match.group(1)}: {match.group(2).strip()}"
    return cleaned


def _is_toc_list(node: Any) -> bool:
    if node.tag != "ol":
        return False
    return "toc-list" in (node.attrs.get("class") or "").split()


def parse_contents_page(
    html: str,
    *,
    toc_url: str,
    book_title: str,
) -> list[dict[str, Any]]:
    """Extract numbered unit sections (with ``section_path``) from a TOC page."""
    doc = parse_html(html)
    toc_lists = find_all(doc, tag="ol", cls="toc-list")
    if not toc_lists:
        raise ValueError(f"core_econ contents page missing toc-list: {toc_url}")
    top = toc_lists[0]

    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in top.children:
        if entry.tag != "li":
            continue
        nested = next(
            (child for child in entry.children if _is_toc_list(child)),
            None,
        )
        if nested is None:
            continue  # frontmatter/endmatter (preface, glossary, index ...)
        unit_title = normalize_unit_title(
            node_text(find_first(entry, cls="toc-entry-text"))
        )
        if not unit_title:
            continue
        for section in nested.children:
            if section.tag != "li":
                continue
            anchor = find_first(section, tag="a")
            if anchor is None:
                continue
            href = (anchor.attrs.get("href") or "").strip()
            if not href:
                continue
            url = canonicalize_url(urljoin(toc_url, href))
            if not is_article_url(url) or url in seen:
                continue
            seen.add(url)
            title = node_text(find_first(section, cls="toc-entry-text")) or node_text(anchor)
            results.append(
                {
                    "url": url,
                    "title": title or None,
                    "book": book_title,
                    "section_path": [book_title, unit_title],
                }
            )
    return results


def discover_articles(task: Any, ctx: Any) -> list[dict[str, Any]]:
    """Fetch both textbook TOC pages and return ordered unit sections."""
    articles: list[dict[str, Any]] = []
    seen: set[str] = set()
    for book in BOOKS:
        toc_url = book["toc_url"]
        resp = ctx.http.get(toc_url, impersonate="chrome", headers=dict(HEADERS))
        if resp.status_code >= 400:
            raise RuntimeError(
                f"core_econ contents request failed: HTTP {resp.status_code} for {toc_url}"
            )
        html = resp.content.decode("utf-8", errors="ignore")
        for item in parse_contents_page(
            html, toc_url=toc_url, book_title=book["book_title"]
        ):
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            articles.append(item)
    return articles


def crawl(task: Any, ctx: Any) -> PluginResult:
    """Dispatch up to ``payload.limit`` new sections; page only on leftover quota."""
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
                    "title": item.get("title"),
                    "section_path": list(item.get("section_path") or []),
                    "book": item.get("book"),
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
