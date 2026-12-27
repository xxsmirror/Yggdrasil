"""Lite plugin for GitHub Trending daily repository rankings."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

SCHEMA_ID = "ranking.item"
SCHEMA_VERSION = "1.0"
BASE_URL = "https://github.com"
VOID_TAGS = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }
)
STARS_TODAY_RE = re.compile(r"([\d,]+)\s+stars?\s+today", re.IGNORECASE)
NUM_RE = re.compile(r"\d[\d,]*")


def _to_int(raw: str) -> int:
    match = NUM_RE.search(raw or "")
    return int(match.group(0).replace(",", "")) if match else 0


def _text(parts: list[str]) -> str:
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


class _TrendingHTMLParser(HTMLParser):
    """Collect raw fields from each ``article.Box-row`` block."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict[str, object]] = []
        self._stack: list[str] = []
        self._repo_href: str = ""
        self._in_h2: bool = False
        self._capture_kind: str | None = None
        self._capture_tag: str = ""
        self._buffers: dict[str, list[str]] = {
            "lang": [], "total_stars": [], "forks": [], "summary": [],
        }
        self._text_parts: list[str] = []

    def _in_article(self) -> bool:
        return bool(self._stack) and self._stack[0] == "article"

    def _start_capture(self, kind: str, tag: str) -> None:
        self._capture_kind = kind
        self._capture_tag = tag

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {key: value or "" for key, value in attrs}
        classes = attr.get("class", "").split()
        if not self._in_article():
            if tag == "article" and "Box-row" in classes:
                self._stack = ["article"]
                self._repo_href = ""
                self._in_h2 = False
                self._capture_kind = None
                self._capture_tag = ""
                self._buffers = {key: [] for key in self._buffers}
                self._text_parts = []
            return

        if tag == "h2":
            self._in_h2 = True
        if tag == "a" and self._in_h2 and not self._repo_href:
            self._repo_href = attr.get("href", "")
        href = attr.get("href", "")
        if tag == "a" and href.endswith("/stargazers"):
            self._start_capture("total_stars", tag)
        elif tag == "a" and href.endswith("/forks"):
            self._start_capture("forks", tag)
        elif attr.get("itemprop") == "programmingLanguage":
            self._start_capture("lang", tag)
        elif tag == "p" and not self._buffers["summary"] and self._capture_kind != "summary":
            self._start_capture("summary", tag)

        if tag not in VOID_TAGS:
            self._stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_article():
            return
        if tag == "h2":
            self._in_h2 = False
        if self._capture_kind is not None and tag == self._capture_tag:
            self._capture_kind = None
            self._capture_tag = ""
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index] == tag:
                del self._stack[index:]
                break
        if not self._stack:
            self.blocks.append(
                {
                    "href": self._repo_href,
                    "lang": _text(self._buffers["lang"]),
                    "total_stars": _text(self._buffers["total_stars"]),
                    "forks": _text(self._buffers["forks"]),
                    "summary": _text(self._buffers["summary"]),
                    "text": _text(self._text_parts),
                }
            )

    def handle_data(self, data: str) -> None:
        if not self._in_article():
            return
        self._text_parts.append(data)
        if self._capture_kind is not None:
            self._buffers[self._capture_kind].append(data)


def _make_record(artifact, site_id: str, task_id: str, entity_key: str, data: dict, at: datetime) -> Record:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    content_hash = hashlib.sha256(canonical).hexdigest()
    return Record(
        record_id=f"{site_id}:{entity_key}:{content_hash[:16]}",
        site_id=site_id,
        task_id=task_id,
        artifact_id=artifact.artifact_id,
        schema_id=SCHEMA_ID,
        schema_version=SCHEMA_VERSION,
        entity_key=entity_key,
        content_hash=content_hash,
        data=data,
        extracted_at=at,
    )


def parse(artifact, raw_bytes: bytes) -> PluginResult:
    """Parse an already-fetched GitHub Trending artifact into ranking records."""
    html_parser = _TrendingHTMLParser()
    html_parser.feed(raw_bytes.decode("utf-8", errors="ignore"))
    html_parser.close()

    source_url = artifact.source_url or ""
    query = parse_qs(urlparse(source_url).query)
    board = (query.get("since") or ["daily"])[0]

    site_id = artifact.site_id
    task_id = artifact.task_id
    now = datetime.now(UTC)
    seen: set[str] = set()
    records: list[Record] = []

    for block in html_parser.blocks:
        href = str(block["href"]).strip().rstrip("/")
        path = urlparse(href).path.strip("/")
        parts = path.split("/")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            continue
        owner, repo = parts[0], parts[1]
        entity_key = f"gh:{owner}/{repo}"
        if entity_key in seen:
            continue
        seen.add(entity_key)

        stars_match = STARS_TODAY_RE.search(str(block["text"]))
        stars_today = _to_int(stars_match.group(1)) if stars_match else 0
        lang = str(block["lang"]).strip()
        total_stars = _to_int(str(block["total_stars"]))
        forks = _to_int(str(block["forks"]))
        summary = str(block["summary"]).strip()

        data = {
            "board": board,
            "rank": len(records) + 1,
            "title": f"{owner}/{repo}",
            "url": f"{BASE_URL}/{owner}/{repo}",
            "metric_name": "stars_today",
            "metric_value": stars_today,
            "summary": summary,
            "tags": [lang] if lang else [],
            "extra": {
                "total_stars": total_stars,
                "forks": forks,
                "owner": owner,
                "repo": repo,
            },
        }
        records.append(_make_record(artifact, site_id, task_id, entity_key, data, now))

    return PluginResult(records=records)
