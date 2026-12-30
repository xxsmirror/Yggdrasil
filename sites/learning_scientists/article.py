"""Article extraction for Learning Scientists blog posts."""

from __future__ import annotations

from typing import Any

from yggdrasil.contracts.plugin import EventSpec, PluginResult

from ._common import (
    DOMAIN_TAG,
    HEADERS,
    MIN_WORD_COUNT,
    build_record,
    canonicalize_url,
    find_all,
    find_first,
    meta_content,
    node_text,
    normalize_published_at,
    parse_html,
    render_markdown,
    word_count,
)

CONTENT_SELECTOR = "div.blog-item-content"
EXCLUDE_SELECTOR: str | None = None


def _extract_title(doc: Any) -> str | None:
    title_node = find_first(doc, cls="entry-title")
    title = node_text(title_node, skip_tags=frozenset({"time", "script", "style"}))
    if title:
        return title
    og_title = meta_content(doc, prop="og:title")
    if og_title:
        for separator in (" — The Learning Scientists", " | The Learning Scientists"):
            if og_title.endswith(separator):
                return og_title[: -len(separator)].strip()
        return og_title.strip()
    return None


def _extract_author(doc: Any) -> str | None:
    names: list[str] = []
    for node in find_all(doc, cls="blog-author-name"):
        text = node_text(node)
        if text and text not in names:
            names.append(text)
    if names:
        return ", ".join(names)
    container = find_first(doc, cls="blog-meta-author")
    if container is not None:
        text = node_text(container)
        if text:
            return text
    return None


def _extract_published_at(doc: Any) -> str | None:
    for node in find_all(doc, tag="time"):
        if node.attrs.get("itemprop", "").lower() == "datepublished":
            normalized = normalize_published_at(node.attrs.get("datetime"))
            if normalized:
                return normalized
    for node in find_all(doc, tag="time"):
        classes = set((node.attrs.get("class") or "").split())
        if "dt-published" in classes:
            normalized = normalize_published_at(node.attrs.get("datetime"))
            if normalized:
                return normalized
    normalized = normalize_published_at(meta_content(doc, prop="article:published_time"))
    if normalized:
        return normalized
    return normalize_published_at(meta_content(doc, prop="og:published_time"))


def _extract_categories(doc: Any) -> list[str]:
    categories: list[str] = []
    for node in find_all(doc, cls="blog-category"):
        text = node_text(node)
        if text and text not in categories:
            categories.append(text)
    return categories


def fetch_article(task: Any, ctx: Any) -> PluginResult:
    """Fetch one article page and emit a clean ``article.item`` record."""
    target_url = task.target_url
    if not target_url:
        raise ValueError("fetch_article requires task.target_url")
    resp = ctx.http.get(target_url, impersonate="chrome", headers=dict(HEADERS))
    if resp.status_code >= 400:
        raise RuntimeError(f"learning_scientists article request failed: HTTP {resp.status_code} for {target_url}")

    html = resp.content.decode("utf-8", errors="ignore")
    doc = parse_html(html)
    canonical_url = canonicalize_url(resp.url or target_url)

    if find_first(doc, cls="blog-item-content") is None:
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

    content_markdown = render_markdown(
        html,
        base_url=canonical_url,
        content_selector=CONTENT_SELECTOR,
        exclude_selector=EXCLUDE_SELECTOR,
    )
    words = word_count(content_markdown)
    if not content_markdown.strip() or words < MIN_WORD_COUNT:
        return PluginResult(
            events=[
                EventSpec(
                    event_type="custom",
                    severity="info",
                    message="skipped short announcement article",
                    metadata={"url": canonical_url, "word_count": words},
                )
            ]
        )

    title = _extract_title(doc)
    if not title:
        raise ValueError(f"learning_scientists article title missing for {canonical_url}")
    categories = _extract_categories(doc)
    published_at = _extract_published_at(doc) or normalize_published_at(task.params.get("published_at"))
    author = _extract_author(doc)

    data = {
        "title": title,
        "url": canonical_url,
        "content_markdown": content_markdown,
        "domain_tag": DOMAIN_TAG,
        "author": author,
        "published_at": published_at,
        "section_path": categories,
        "lang": "en",
        "word_count": words,
        "extra": {
            "site": task.site_id,
            "categories": categories,
        },
    }
    record = build_record(task=task, canonical_url=canonical_url, data=data)
    return PluginResult(records=[record])
