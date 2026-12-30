"""Article extraction for Barbell Medicine blog posts."""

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

CONTENT_SELECTOR = "div.bbm-single-content"
# In-article promo cards / share widgets are not part of the essay body.
EXCLUDE_SELECTOR = "div.bbm-cta-card, div.bbm-share"


def _extract_title(doc: Any) -> str | None:
    title = node_text(find_first(doc, cls="bbm-single-title"))
    if title:
        return title
    og_title = meta_content(doc, prop="og:title")
    if og_title:
        for separator in (" | Barbell Medicine", " | BBM"):
            if og_title.endswith(separator):
                return og_title[: -len(separator)].strip()
        return og_title.strip()
    return None


def _extract_author(doc: Any) -> str | None:
    container = find_first(doc, cls="bbm-single-author-name")
    if container is not None:
        names = [node_text(anchor) for anchor in find_all(container, tag="a")]
        names = [name for name in names if name]
        if names:
            return ", ".join(dict.fromkeys(names))
        text = node_text(container)
        if text:
            return text
    meta = find_first(doc, cls="bbm-single-meta")
    if meta is not None:
        names = [node_text(anchor) for anchor in find_all(meta, tag="a")]
        names = [name for name in names if name]
        if names:
            return ", ".join(dict.fromkeys(names))
    return None


def _extract_published_at(doc: Any) -> str | None:
    for prop in ("article:published_time", "og:published_time"):
        normalized = normalize_published_at(meta_content(doc, prop=prop))
        if normalized:
            return normalized
    for node in find_all(doc, tag="time"):
        if node.attrs.get("itemprop", "").lower() == "datepublished":
            normalized = normalize_published_at(node.attrs.get("datetime"))
            if normalized:
                return normalized
    return None


def _extract_categories(doc: Any) -> list[str]:
    categories: list[str] = []
    for container in find_all(doc, cls="bbm-single-category"):
        for anchor in find_all(container, tag="a"):
            text = node_text(anchor)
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
        raise RuntimeError(f"barbell_medicine article request failed: HTTP {resp.status_code} for {target_url}")

    html = resp.content.decode("utf-8", errors="ignore")
    doc = parse_html(html)
    canonical_url = canonicalize_url(resp.url or target_url)

    if find_first(doc, cls="bbm-single-content") is None:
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
        raise ValueError(f"barbell_medicine article title missing for {canonical_url}")
    categories = _extract_categories(doc)
    published_at = _extract_published_at(doc) or normalize_published_at(task.params.get("published_at"))
    author = _extract_author(doc)
    slug = task.params.get("slug") if isinstance(task.params.get("slug"), str) else ""
    if not slug:
        slug = canonical_url.rsplit("/", 1)[-1]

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
            "slug": slug,
        },
    }
    record = build_record(task=task, canonical_url=canonical_url, data=data)
    return PluginResult(records=[record])
