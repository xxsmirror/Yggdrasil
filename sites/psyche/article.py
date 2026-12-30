"""Article extraction for Psyche Guides and Ideas."""

from __future__ import annotations

import json
from typing import Any

from yggdrasil.contracts.plugin import EventSpec, PluginResult

from ._common import (
    DOMAIN_TAG,
    HEADERS,
    MIN_WORD_COUNT,
    build_record,
    canonicalize_url,
    content_type_for_url,
    find_all,
    find_by_id,
    find_first,
    meta_content,
    node_text,
    normalize_published_at,
    parse_html,
    raw_node_text,
    render_markdown,
    word_count,
)

GUIDE_CONTENT_SELECTOR = "div#guide-content div.group"
IDEA_CONTENT_SELECTOR = "div.article-content"
GUIDE_EXCLUDE_SELECTOR = (
    "figure.ld-newsletter-block-wrapper, div.mt-10, div.flex.flex-wrap.gap-x-6"
)
IDEA_EXCLUDE_SELECTOR = "figure.ld-newsletter-block-wrapper, div.mt-10"


def _json_ld_items(doc: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for node in find_all(doc, tag="script"):
        if (node.attrs.get("type") or "").strip().lower() != "application/ld+json":
            continue
        raw = raw_node_text(node).strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            candidates = parsed
        elif isinstance(parsed, dict):
            graph = parsed.get("@graph")
            candidates = graph if isinstance(graph, list) else [parsed]
        else:
            continue
        for candidate in candidates:
            if isinstance(candidate, dict):
                items.append(candidate)
    return items


def _has_type(item: dict[str, Any], wanted: str) -> bool:
    raw = item.get("@type")
    if isinstance(raw, str):
        return raw == wanted
    if isinstance(raw, list):
        return any(str(entry) == wanted for entry in raw)
    return False


def _article_item(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in items:
        if _has_type(item, "Article"):
            return item
    return None


def _author_from_items(items: list[dict[str, Any]]) -> str | None:
    article = _article_item(items)
    if article is None:
        return None
    raw = article.get("author")
    names: list[str] = []
    entries = raw if isinstance(raw, list) else [raw]
    for entry in entries:
        if isinstance(entry, dict):
            name = entry.get("name")
        elif isinstance(entry, str):
            name = entry
        else:
            name = None
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return ", ".join(names) if names else None


def _breadcrumb_chains(items: list[dict[str, Any]]) -> list[list[str]]:
    chains: list[list[str]] = []
    for item in items:
        if not _has_type(item, "BreadcrumbList"):
            continue
        elements = item.get("itemListElement")
        if not isinstance(elements, list):
            continue
        chain: list[str] = []
        for element in elements:
            if not isinstance(element, dict):
                continue
            name = element.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            if not element.get("item"):
                continue  # trailing current-page entry carries no URL
            chain.append(name.strip())
        if chain:
            chains.append(chain)
    return chains


def _section_path(
    items: list[dict[str, Any]],
    *,
    content_type: str,
    title: str,
) -> tuple[list[str], list[str]]:
    chains = _breadcrumb_chains(items)
    type_chains = [chain for chain in chains if chain and chain[0] == content_type]
    topic_chains = [chain for chain in chains if not (chain and chain[0] == content_type)]
    topics: list[str] = []
    if topic_chains:
        topics = topic_chains[0]
    elif type_chains and len(type_chains[0]) > 1:
        topics = type_chains[0][1:]
    topics = [name for name in topics if name and name != title]
    section_path = [content_type, *topics]
    return section_path, topics


def _extract_title(doc: Any, items: list[dict[str, Any]]) -> str | None:
    heading = node_text(find_first(doc, tag="h1"))
    if heading:
        return heading
    article = _article_item(items)
    if article is not None:
        headline = article.get("headline")
        if isinstance(headline, str) and headline.strip():
            return headline.strip()
    og_title = meta_content(doc, prop="og:title")
    if og_title:
        for separator in (" | Psyche Guides", " | Psyche Ideas", " | Psyche"):
            if og_title.endswith(separator):
                return og_title[: -len(separator)].strip()
        return og_title.strip()
    return None


def _extract_published_at(doc: Any, items: list[dict[str, Any]], task: Any) -> str | None:
    article = _article_item(items)
    if article is not None:
        normalized = normalize_published_at(article.get("datePublished"))
        if normalized:
            return normalized
    for prop, name in (
        ("article:published_time", None),
        (None, "article:published_time"),
    ):
        normalized = normalize_published_at(meta_content(doc, prop=prop, name=name))
        if normalized:
            return normalized
    return normalize_published_at(task.params.get("published_at"))


def fetch_article(task: Any, ctx: Any) -> PluginResult:
    """Fetch one Psyche page and emit a clean ``article.item`` record."""
    target_url = task.target_url
    if not target_url:
        raise ValueError("fetch_article requires task.target_url")
    resp = ctx.http.get(target_url, impersonate="chrome", headers=dict(HEADERS))
    if resp.status_code >= 400:
        raise RuntimeError(f"psyche article request failed: HTTP {resp.status_code} for {target_url}")

    html = resp.content.decode("utf-8", errors="ignore")
    doc = parse_html(html)
    canonical_url = canonicalize_url(resp.url or target_url)
    content_type = content_type_for_url(canonical_url)
    if content_type is None:
        return PluginResult(
            events=[
                EventSpec(
                    event_type="custom",
                    severity="info",
                    message="skipped non-article page: unsupported section",
                    metadata={"url": canonical_url},
                )
            ]
        )

    if find_first(doc, cls="article-content") is None:
        return PluginResult(
            events=[
                EventSpec(
                    event_type="custom",
                    severity="info",
                    message="skipped non-article page: content container missing",
                    metadata={"url": canonical_url},
                )
            ]
        )

    if content_type == "Guides" and find_by_id(doc, "guide-content") is not None:
        content_selector = GUIDE_CONTENT_SELECTOR
        exclude_selector: str | None = GUIDE_EXCLUDE_SELECTOR
    else:
        content_selector = IDEA_CONTENT_SELECTOR
        exclude_selector = IDEA_EXCLUDE_SELECTOR

    content_markdown = render_markdown(
        html,
        base_url=canonical_url,
        content_selector=content_selector,
        exclude_selector=exclude_selector,
    )
    words = word_count(content_markdown)
    if not content_markdown.strip() or words < MIN_WORD_COUNT:
        return PluginResult(
            events=[
                EventSpec(
                    event_type="custom",
                    severity="info",
                    message="skipped short article",
                    metadata={"url": canonical_url, "word_count": words},
                )
            ]
        )

    items = _json_ld_items(doc)
    title = _extract_title(doc, items)
    if not title:
        raise ValueError(f"psyche article title missing for {canonical_url}")
    section_path, topics = _section_path(items, content_type=content_type, title=title)
    author = _author_from_items(items) or meta_content(doc, name="author")
    published_at = _extract_published_at(doc, items, task)

    data = {
        "title": title,
        "url": canonical_url,
        "content_markdown": content_markdown,
        "domain_tag": DOMAIN_TAG,
        "author": author,
        "published_at": published_at,
        "section_path": section_path,
        "lang": "en",
        "word_count": words,
        "extra": {
            "site": task.site_id,
            "content_type": content_type,
            "categories": topics,
        },
    }
    record = build_record(task=task, canonical_url=canonical_url, data=data)
    return PluginResult(records=[record])
