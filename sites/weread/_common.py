"""Shared helpers for WeRead plugin modules."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://weread.qq.com/web/category/rising",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept": "application/json, text/plain, */*",
}

BOARD_LABELS = {
    "rising": "飙升榜",
    "all": "总榜",
}

DEFAULT_URLS = {
    "rising": "https://weread.qq.com/web/bookListInCategory/rising?rank=1",
    "all": "https://weread.qq.com/web/bookListInCategory/all?rank=1",
}


def rating_to_pct(new_rating: Any) -> float | None:
    """Convert WeRead per-mille newRating (e.g. 925) to percentage (92.5)."""
    if new_rating is None or isinstance(new_rating, bool):
        return None
    try:
        value = float(new_rating)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return round(value / 10.0, 1)


def build_book_url(book_info: dict[str, Any], item: dict[str, Any], title: str) -> str:
    """Prefer URL provided by API; otherwise build a stable search URL."""
    for source in (book_info, item):
        for key in ("url", "bookUrl", "link"):
            candidate = source.get(key)
            if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                return candidate
    return "https://weread.qq.com/web/search/books?keyword=" + urllib.parse.quote(title or "")


def build_tags(category: Any, board_label: str) -> list[str]:
    tags: list[str] = []
    if isinstance(category, str) and category.strip():
        for part in re.split(r"[-/]", category):
            cleaned = part.strip()
            if cleaned and cleaned not in tags:
                tags.append(cleaned)
    if board_label and board_label not in tags:
        tags.append(board_label)
    return tags


def build_summary(
    author: Any, rating_pct: float | None, reading_count: Any
) -> str:
    parts: list[str] = []
    if author:
        parts.append(f"作者: {author}")
    if rating_pct is not None:
        parts.append(f"推荐值 {rating_pct}%")
    if reading_count is not None and reading_count != "":
        parts.append(f"在读 {reading_count}")
    return " | ".join(parts)
