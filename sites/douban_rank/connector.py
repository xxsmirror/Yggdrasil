"""Douban book and movie chart connector (full mode, stdlib-only parsing)."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from yggdrasil.contracts.errors import CapabilityNotDeclaredError
from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

SCHEMA_ID = "ranking.item"
SCHEMA_VERSION = "1.0"

BOOK_BASE = "https://book.douban.com"
MOVIE_BASE = "https://movie.douban.com"
BOOK_URL = f"{BOOK_BASE}/chart"
MOVIE_URL = f"{MOVIE_BASE}/chart"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BOOK_SID_RE = re.compile(r"(?:book\.douban\.com)?/subject/(\d+)")
MOVIE_SID_RE = re.compile(r"(?:movie\.douban\.com)?/subject/(\d+)")
RATING_RE = re.compile(r"\d+(?:\.\d+)?")
VOTES_RE = re.compile(r"(\d+)\s*人评价")

_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)
_BREAK_TAGS = frozenset({"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "section", "ul"})


class _Node:
    def __init__(self, tag: str, attrs: dict[str, str], parent: _Node | None = None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[_Node | str] = []

    def has_class(self, name: str) -> bool:
        return name in self.attrs.get("class", "").split()

    def class_has(self, part: str) -> bool:
        return part in self.attrs.get("class", "")


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document", {})
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        clean_attrs = {k.lower(): (v or "") for k, v in attrs}
        parent = self._stack[-1]
        node = _Node(tag, clean_attrs, parent)
        parent.children.append(node)
        if tag == "br":
            parent.children.append("\n")
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        clean_attrs = {k.lower(): (v or "") for k, v in attrs}
        self._stack[-1].children.append(_Node(tag.lower(), clean_attrs, self._stack[-1]))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag:
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        self._stack[-1].children.append(data)


def _parse_tree(raw: bytes | str) -> _Node:
    text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else raw
    parser = _TreeBuilder()
    parser.feed(text)
    parser.close()
    return parser.root


def _walk(node: _Node):
    yield node
    for child in node.children:
        if isinstance(child, _Node):
            yield from _walk(child)


def _raw_text(node: _Node) -> str:
    parts: list[str] = []
    for item in node.children:
        if isinstance(item, str):
            parts.append(item)
        else:
            if item.tag in _BREAK_TAGS:
                parts.append("\n")
            parts.append(_raw_text(item))
            if item.tag in _BREAK_TAGS:
                parts.append("\n")
    return "".join(parts)


def _clean(text: str) -> str:
    return " ".join(text.split())


def _text(node: _Node) -> str:
    return _clean(_raw_text(node))


def _meta_text(text: str) -> str:
    cleaned = _clean(text)
    return re.sub(r"\s*/\s*", " / ", cleaned).strip(" /")


def _find_subject_link(node: _Node, domain: str, sid_re: re.Pattern[str]):
    base = f"https://{domain}.douban.com"
    for sub in _walk(node):
        if sub.tag != "a":
            continue
        href = sub.attrs.get("href", "")
        if not (href.startswith("/subject/") or f"{domain}.douban.com/subject/" in href):
            continue
        match = sid_re.search(href)
        if match:
            return match.group(1), f"{base}/subject/{match.group(1)}/", sub
    return None


def _find_rating(node: _Node) -> float | None:
    for sub in _walk(node):
        if sub.class_has("rating_nums"):
            match = RATING_RE.search(_text(sub))
            return float(match.group(0)) if match else None
    for sub in _walk(node):
        if sub.tag in ("p", "div") and sub.class_has("rating"):
            for inner in _walk(sub):
                if inner.tag == "span" and (
                    inner.class_has("font-small") or inner.class_has("rating_nums")
                ):
                    match = RATING_RE.search(_text(inner))
                    if match:
                        return float(match.group(0))
            head = _text(sub).split("(")[0]
            match = RATING_RE.search(head)
            return float(match.group(0)) if match else None
    return None


def _find_votes(node: _Node) -> int | None:
    match = VOTES_RE.search(_text(node))
    return int(match.group(1)) if match else None


def _book_category(node: _Node) -> str | None:
    cur: _Node | None = node
    while cur is not None:
        for key in ("data-category", "data-tab", "id"):
            val = cur.attrs.get(key, "")
            if "非虚构" in val:
                return "非虚构"
            if "虚构" in val:
                return "虚构"
        if cur.parent is not None:
            siblings = [
                c for c in cur.parent.children if isinstance(c, _Node)
            ]
            idx = siblings.index(cur)
            for sib in reversed(siblings[:idx]):
                sib_text = _text(sib)
                if len(sib_text) <= 40:
                    if "非虚构" in sib_text:
                        return "非虚构"
                    if "虚构" in sib_text:
                        return "虚构"
        cur = cur.parent
    return None


def _book_candidates(root: _Node) -> list[_Node]:
    for pred in (
        lambda n: n.tag == "li" and n.has_class("media"),
        lambda n: n.tag == "li",
        lambda n: n.tag in ("div", "tr") and (n.has_class("item") or n.class_has("media")),
    ):
        found = [
            n for n in _walk(root)
            if pred(n) and _find_subject_link(n, "book", BOOK_SID_RE) is not None
        ]
        if found:
            return found
    return []


def _movie_candidates(root: _Node) -> list[_Node]:
    for pred in (
        lambda n: n.tag == "tr" and n.has_class("item"),
        lambda n: n.tag == "tr",
        lambda n: n.tag in ("li", "div") and n.has_class("item"),
    ):
        found = [
            n for n in _walk(root)
            if pred(n) and _find_subject_link(n, "movie", MOVIE_SID_RE) is not None
        ]
        if found:
            return found
    return []


def _book_summary(node: _Node) -> str:
    for sub in _walk(node):
        if sub.tag in ("p", "div") and (
            sub.class_has("subject-abstract") or sub.class_has("meta")
        ):
            txt = _meta_text(_text(sub))
            if txt:
                return txt
    for sub in _walk(node):
        if sub.tag == "p" and not sub.class_has("subject-rating"):
            txt = _meta_text(_text(sub))
            if "/" in txt and len(txt) < 240:
                return txt
    return ""


def _book_title(node: _Node) -> str:
    for sub in _walk(node):
        if sub.tag in ("h2", "h3"):
            for inner in _walk(sub):
                if inner.tag == "a" and "/subject/" in inner.attrs.get("href", ""):
                    txt = _text(inner)
                    if txt:
                        return txt
    for cls in ("media__title", "title"):
        for sub in _walk(node):
            if sub.has_class(cls) or cls in sub.attrs.get("class", ""):
                txt = _text(sub)
                if txt:
                    return txt
    for sub in _walk(node):
        if sub.tag != "a":
            continue
        href = sub.attrs.get("href", "")
        if "/subject/" not in href or "/buylinks" in href:
            continue
        txt = _text(sub) or _clean(sub.attrs.get("title", ""))
        if txt and not txt.endswith("元"):
            return txt.split("\n")[0].strip()
    return ""


def _book_tags(node: _Node) -> tuple[list[str], str | None]:
    tags: list[str] = []
    for sub in _walk(node):
        if sub.tag == "span" and sub.has_class("tag"):
            txt = _text(sub)
            if txt and txt not in tags:
                tags.append(txt)
    category = _book_category(node)
    if category is None:
        if "非虚构" in tags:
            category = "非虚构"
        elif "虚构" in tags:
            category = "虚构"
    if category and category not in tags:
        tags.insert(0, category)
    return tags, category


def parse_book_chart(raw: bytes, board: str = "book_chart") -> list[dict[str, Any]]:
    root = _parse_tree(raw)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in _book_candidates(root):
        link_info = _find_subject_link(node, "book", BOOK_SID_RE)
        if link_info is None:
            continue
        sid, url, _anchor = link_info
        if sid in seen:
            continue
        title = _book_title(node)
        if not title:
            continue
        seen.add(sid)
        tags, category = _book_tags(node)
        items.append({
            "board": board,
            "title": title,
            "url": url,
            "metric_name": "rating",
            "metric_value": _find_rating(node),
            "summary": _book_summary(node),
            "tags": tags,
            "extra": {
                "subject_id": sid,
                "votes": _find_votes(node),
                "category": category,
            },
            "_entity_key": f"douban:book:{sid}",
        })
    return items


def _movie_title_and_aliases(anchor: _Node) -> tuple[str, list[str]]:
    lines = [_clean(part) for part in _raw_text(anchor).split("\n") if _clean(part)]
    title_attr = _clean(anchor.attrs.get("title", ""))
    if not lines:
        return title_attr, []
    main = lines[0]
    alias_lines = lines[1:]
    if " / " in main and len(lines) == 1:
        parts = [p.strip() for p in main.split("/") if p.strip()]
        main = parts[0]
        alias_lines = parts[1:]
    aliases: list[str] = []
    for line in alias_lines:
        for part in line.split("/"):
            alias = _clean(part)
            if alias and alias != main and alias not in aliases:
                aliases.append(alias)
    return main or title_attr, aliases


def _movie_summary(node: _Node) -> str:
    for sub in _walk(node):
        if sub.tag == "p" and ("pl" in sub.attrs.get("class", "").split() or "/" in _text(sub)):
            return _meta_text(_text(sub))
    return ""


def parse_movie_chart(raw: bytes, board: str = "movie_chart") -> list[dict[str, Any]]:
    root = _parse_tree(raw)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in _movie_candidates(root):
        link_info = _find_subject_link(node, "movie", MOVIE_SID_RE)
        if link_info is None:
            continue
        sid, url, anchor = link_info
        if sid in seen:
            continue
        title, aliases = _movie_title_and_aliases(anchor)
        if not title:
            title = _clean(anchor.attrs.get("title", ""))
        if not title:
            continue
        seen.add(sid)
        summary = _movie_summary(node)
        tags = ["电影", "新片榜"] if board == "movie_chart" else ["电影", board]
        items.append({
            "board": board,
            "title": title,
            "url": url,
            "metric_name": "rating",
            "metric_value": _find_rating(node),
            "summary": summary,
            "tags": tags,
            "extra": {
                "subject_id": sid,
                "votes": _find_votes(node),
                "aliases": aliases,
            },
            "_entity_key": f"douban:movie:{sid}",
        })
    return items


def _save_raw_artifact(ctx: Any, raw: bytes, task: Any, url: str, content_type: str | None) -> str | None:
    try:
        writer = ctx.artifact_writer
    except (CapabilityNotDeclaredError, AttributeError):
        return None
    if not callable(writer):
        return None
    try:
        saved = writer(
            raw,
            source_url=url,
            content_type=content_type or "text/html",
            site_id=task.site_id,
            task_id=task.task_id,
        )
    except TypeError:
        saved = writer(raw)
    except (OSError, RuntimeError, ValueError):
        return None
    if isinstance(saved, dict):
        return saved.get("artifact_id")
    return getattr(saved, "artifact_id", None)


def run(task: Any, ctx: Any) -> PluginResult:
    """Collect a Douban book or movie chart through the gated HTTP capability."""
    params = getattr(task, "params", None) or {}
    action = getattr(task, "action", "") or ""
    is_book = params.get("board") == "book_chart" or action == "poll_book"
    board = params.get("board") or ("book_chart" if is_book else "movie_chart")
    url = task.target_url or (BOOK_URL if is_book else MOVIE_URL)
    referer = f"{BOOK_BASE}/" if is_book else f"{MOVIE_BASE}/"
    resp = ctx.http.get(
        url,
        impersonate="chrome",
        headers={
            "User-Agent": USER_AGENT,
            "Referer": referer,
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    raw = resp.content
    artifact_id = _save_raw_artifact(ctx, raw, task, url, getattr(resp, "content_type", None))
    items = (
        parse_book_chart(raw, board=board)
        if is_book
        else parse_movie_chart(raw, board=board)
    )
    extracted_at = getattr(task, "updated_at", None)
    if not isinstance(extracted_at, datetime):
        extracted_at = datetime.now(UTC)

    records: list[Record] = []
    for rank, item in enumerate(items, start=1):
        entity_key = item.pop("_entity_key")
        data = {"rank": rank, **item}
        content_hash = hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        records.append(
            Record(
                record_id=uuid.uuid4().hex,
                site_id=task.site_id,
                task_id=task.task_id,
                artifact_id=artifact_id,
                schema_id=SCHEMA_ID,
                schema_version=SCHEMA_VERSION,
                entity_key=entity_key,
                content_hash=content_hash,
                data=data,
                extracted_at=extracted_at,
            )
        )
    return PluginResult(records=records)
