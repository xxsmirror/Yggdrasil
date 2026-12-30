"""Shared helpers for the CORE Econ long-form corpus plugin."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from yggdrasil.contracts.record import Record

SITE_ID = "core_econ"
DOMAIN_TAG = "finance_econ"
SCHEMA_ID = "article.item"
SCHEMA_VERSION = "1.0"
DEFAULT_LIMIT = 5
# Stub pages fall below this and are skipped.
MIN_WORD_COUNT = 100

BOOK_TITLES = {
    "microeconomics": "The Economy 2.0: Microeconomics",
    "macroeconomics": "The Economy 2.0: Macroeconomics",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "srsltid",
    }
)

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_MARKDOWN_MODULE_NAME = "yggdrasil.capabilities.markdown"


def _markdown_module() -> Any:
    """Load the shared pure-stdlib Markdown capability lazily."""
    return importlib.import_module(_MARKDOWN_MODULE_NAME)


def render_markdown(
    html: str,
    *,
    base_url: str,
    content_selector: str,
    exclude_selector: str | None = None,
) -> str:
    """Convert section HTML to Markdown using the shared capability."""
    module = _markdown_module()
    return module.html_to_markdown(
        html,
        base_url=base_url,
        content_selector=content_selector,
        exclude_selector=exclude_selector,
    )


def word_count(markdown: str) -> int:
    """Count words in Markdown using the shared capability."""
    return int(_markdown_module().count_words(markdown))


def parse_limit(value: Any) -> int:
    """Parse ``payload.limit`` with a safe default of 5."""
    if isinstance(value, bool):
        return DEFAULT_LIMIT
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return parsed if parsed >= 1 else DEFAULT_LIMIT


def parse_offset(value: Any) -> int:
    """Parse a non-negative pagination offset (defaults to 0)."""
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed >= 0 else 0


def existing_entity_keys(task: Any) -> set[str]:
    """Return entity keys already anchored in ``entity_latest`` (injected by runtime)."""
    raw = task.params.get("existing_entity_keys")
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(key) for key in raw}
    return set()


def canonicalize_url(url: str) -> str:
    """Return a normalized absolute URL without tracking params or fragment."""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    if netloc in ("core-econ.org", "www.core-econ.org") and path.startswith("/the-economy/"):
        netloc = "books.core-econ.org"
    if scheme == "http" and netloc.endswith("core-econ.org"):
        scheme = "https"
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and key.lower() not in TRACKING_PARAMS
    ]
    if path != "/":
        path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, urlencode(sorted(query)), ""))


def book_slug_for_url(url: str) -> str | None:
    """Return ``microeconomics``/``macroeconomics`` for a textbook URL."""
    parts = [part for part in urlsplit(url).path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "the-economy" and parts[1] in BOOK_TITLES:
        return parts[1]
    return None


def book_title_for_url(url: str) -> str | None:
    """Return the full textbook title for a section URL."""
    slug = book_slug_for_url(url)
    return BOOK_TITLES.get(slug) if slug else None


def is_article_url(url: str) -> bool:
    """Return True for Economy 2.0 book section pages."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower()
    if host not in ("books.core-econ.org", "www.core-econ.org", "core-econ.org"):
        return False
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 3 or parts[0] != "the-economy" or parts[1] not in BOOK_TITLES:
        return False
    filename = parts[2].lower()
    return filename.endswith(".html") and filename != "0-3-contents.html"


def entity_key(site_id: str, canonical_url: str) -> str:
    """Build the stable site-scoped entity key for one section URL."""
    return f"{site_id}:article:{canonical_url}"


def normalize_published_at(value: Any) -> str | None:
    """Normalize a date/datetime/RFC-2822 string to ``YYYY-MM-DD`` (UTC)."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    if match:
        return match.group(1)
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d")


def build_record(
    *,
    task: Any,
    canonical_url: str,
    data: dict[str, Any],
) -> Record:
    """Wrap an ``article.item`` data dict into a deterministic Record."""
    key = entity_key(task.site_id, canonical_url)
    content_hash = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return Record(
        record_id=uuid.uuid5(uuid.NAMESPACE_URL, key).hex,
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=None,
        schema_id=SCHEMA_ID,
        schema_version=SCHEMA_VERSION,
        entity_key=key,
        content_hash=content_hash,
        data=data,
        extracted_at=datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# Tiny stdlib HTML tree for metadata extraction (content goes through markdown)
# ---------------------------------------------------------------------------


@dataclass
class Node:
    """Minimal DOM node."""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["Node"] = field(default_factory=list)
    text: str = ""


class _DOMBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node(tag="#root")
        self._stack: list[Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(
            tag=tag.lower(),
            attrs={key.lower(): (value or "") for key, value in attrs},
        )
        self._stack[-1].children.append(node)
        if node.tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(
            tag=tag.lower(),
            attrs={key.lower(): (value or "") for key, value in attrs},
        )
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self._stack[-1].children.append(Node(tag="#text", text=data))


def parse_html(html: str) -> Node:
    """Parse HTML into a tolerant lightweight tree."""
    builder = _DOMBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def _classes(node: Node) -> set[str]:
    return set((node.attrs.get("class") or "").split())


def find_all(
    root: Node,
    *,
    tag: str | None = None,
    cls: str | None = None,
) -> list[Node]:
    """Depth-first search for nodes matching an optional tag and class."""
    matches: list[Node] = []
    wanted_class = cls.split() if cls else []

    def walk(node: Node) -> None:
        if node.tag != "#text":
            tag_ok = tag is None or node.tag == tag
            cls_ok = not wanted_class or set(wanted_class).issubset(_classes(node))
            if tag_ok and cls_ok:
                matches.append(node)
        for child in node.children:
            walk(child)

    walk(root)
    return matches


def find_first(
    root: Node,
    *,
    tag: str | None = None,
    cls: str | None = None,
) -> Node | None:
    """Return the first node matching an optional tag and class."""
    found = find_all(root, tag=tag, cls=cls)
    return found[0] if found else None


def node_text(
    node: Node | None,
    *,
    skip_tags: frozenset[str] = frozenset({"script", "style", "noscript", "svg", "template"}),
) -> str:
    """Extract whitespace-collapsed text, skipping script/style subtrees."""
    if node is None:
        return ""
    parts: list[str] = []

    def walk(current: Node) -> None:
        if current.tag == "#text":
            parts.append(current.text)
            return
        if current.tag in skip_tags:
            return
        for child in current.children:
            walk(child)

    walk(node)
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def meta_content(root: Node, *, prop: str | None = None, name: str | None = None) -> str | None:
    """Return a ``<meta>`` content attribute by ``property`` or ``name``."""
    for node in find_all(root, tag="meta"):
        if prop is not None and node.attrs.get("property", "").lower() == prop.lower():
            content = node.attrs.get("content", "").strip()
            if content:
                return content
        if name is not None and node.attrs.get("name", "").lower() == name.lower():
            content = node.attrs.get("content", "").strip()
            if content:
                return content
    return None
