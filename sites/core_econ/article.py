"""Section extraction for CORE Econ's The Economy 2.0."""

from __future__ import annotations

from typing import Any

from yggdrasil.contracts.plugin import EventSpec, PluginResult

from ._common import (
    DOMAIN_TAG,
    HEADERS,
    MIN_WORD_COUNT,
    book_title_for_url,
    build_record,
    canonicalize_url,
    find_first,
    meta_content,
    node_text,
    normalize_published_at,
    parse_html,
    render_markdown,
    word_count,
)

CONTENT_SELECTOR = "div.content"
EXCLUDE_SELECTOR = (
    "h1, div.box.citation, div.chapter-opener-wrapper, "
    "div.figure-buttons, span.figure-download, div.video"
)
AUTHOR = "The CORE Team"


def _extract_title(doc: Any, task: Any) -> str | None:
    heading = node_text(find_first(doc, tag="h2"))
    if heading:
        return heading
    param_title = task.params.get("title")
    if isinstance(param_title, str) and param_title.strip():
        return param_title.strip()
    og_title = meta_content(doc, prop="og:title")
    if og_title:
        return og_title.strip()
    return None


def _extract_section_path(task: Any, canonical_url: str) -> list[str]:
    raw = task.params.get("section_path")
    if isinstance(raw, (list, tuple)):
        parts = [str(part).strip() for part in raw if str(part).strip()]
        if parts:
            return parts
    book_title = book_title_for_url(canonical_url)
    return [book_title] if book_title else []


def _extract_published_at(doc: Any, task: Any) -> str | None:
    for prop, name in (("esdate", None), (None, "esdate")):
        normalized = normalize_published_at(meta_content(doc, prop=prop, name=name))
        if normalized:
            return normalized
    return normalize_published_at(task.params.get("published_at"))


def fetch_article(task: Any, ctx: Any) -> PluginResult:
    """Fetch one textbook section and emit a clean ``article.item`` record."""
    target_url = task.target_url
    if not target_url:
        raise ValueError("fetch_article requires task.target_url")
    resp = ctx.http.get(target_url, impersonate="chrome", headers=dict(HEADERS))
    if resp.status_code >= 400:
        raise RuntimeError(
            f"core_econ section request failed: HTTP {resp.status_code} for {target_url}"
        )

    html = resp.content.decode("utf-8", errors="ignore")
    doc = parse_html(html)
    canonical_url = canonicalize_url(resp.url or target_url)

    if find_first(doc, tag="div", cls="content") is None:
        return PluginResult(
            events=[
                EventSpec(
                    event_type="custom",
                    severity="info",
                    message="skipped non-section page: content container missing",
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
                    message="skipped short section",
                    metadata={"url": canonical_url, "word_count": words},
                )
            ]
        )

    title = _extract_title(doc, task)
    if not title:
        raise ValueError(f"core_econ section title missing for {canonical_url}")
    section_path = _extract_section_path(task, canonical_url)
    author = AUTHOR
    published_at = _extract_published_at(doc, task)
    lang = (meta_content(doc, prop="eslang") or meta_content(doc, name="eslang") or "en").strip()

    data = {
        "title": title,
        "url": canonical_url,
        "content_markdown": content_markdown,
        "domain_tag": DOMAIN_TAG,
        "author": author,
        "published_at": published_at,
        "section_path": section_path,
        "lang": lang or "en",
        "word_count": words,
        "extra": {
            "site": task.site_id,
            "book": section_path[0] if section_path else None,
            "unit": section_path[1] if len(section_path) > 1 else None,
        },
    }
    record = build_record(task=task, canonical_url=canonical_url, data=data)
    return PluginResult(records=[record])
