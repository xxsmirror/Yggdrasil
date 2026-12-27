"""Lite plugin for Bangumi anime subject rankings."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from html.parser import HTMLParser

from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

SCHEMA_ID = "ranking.item"
SCHEMA_VERSION = "1.0"
BASE_URL = "https://bgm.tv"
VOID_TAGS = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }
)
SUBJECT_RE = re.compile(r"/subject/(\d+)")
ITEM_ID_RE = re.compile(r"item_(\d+)")
RATING_COUNT_RE = re.compile(r"([\d,]+)\s*人(?:评分|评价)")
FLOAT_RE = re.compile(r"\d+(?:\.\d+)?")
INT_RE = re.compile(r"\d[\d,]*")


def _text(parts: list[str]) -> str:
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


class _BrowserHTMLParser(HTMLParser):
    """Collect ``#browserItemList > li`` items and their subject fields."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict[str, object]] = []
        self._stack: list[str] = []
        self._in_item: bool = False
        self._captures: list[tuple[str, str]] = []
        self._buffers: dict[str, list[str]] = {}
        self._text_parts: list[str] = []
        self._subject_id: str = ""
        self._title_attr: str = ""

    def _start_item(self, attrs: dict[str, str]) -> None:
        self._in_item = True
        self._captures = []
        self._buffers = {
            key: []
            for key in ("title", "h3_title", "original_title", "rating", "rank", "summary")
        }
        self._text_parts = []
        self._subject_id = ITEM_ID_RE.search(attrs.get("id", "")).group(1) if ITEM_ID_RE.search(attrs.get("id", "")) else ""
        self._title_attr = ""

    def _finish_item(self) -> None:
        self._in_item = False
        self.items.append(
            {
                "subject_id": self._subject_id,
                "title_attr": self._title_attr,
                "title": _text(self._buffers.get("title", [])),
                "h3_title": _text(self._buffers.get("h3_title", [])),
                "original_title": _text(self._buffers.get("original_title", [])),
                "rating": _text(self._buffers.get("rating", [])),
                "rank": _text(self._buffers.get("rank", [])),
                "summary": _text(self._buffers.get("summary", [])),
                "text": _text(self._text_parts),
            }
        )

    def _capture(self, kind: str, tag: str) -> None:
        self._captures.append((kind, tag))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {key: value or "" for key, value in attrs}
        classes = attr.get("class", "").split()
        if self._stack[0:1] != ["ul"]:
            if tag == "ul" and attr.get("id") == "browserItemList":
                self._stack = ["ul"]
            return

        if tag == "li" and not self._in_item:
            self._start_item(attr)
            self._stack.append("li")
            return

        if not self._in_item:
            if tag not in VOID_TAGS:
                self._stack.append(tag)
            return

        href = attr.get("href", "")
        if not self._subject_id:
            subject_match = SUBJECT_RE.search(href)
            if subject_match:
                self._subject_id = subject_match.group(1)
        if tag == "a" and (
            "subjectTitle" in classes or ("l" in classes and "h3" in self._stack)
        ):
            self._title_attr = attr.get("title", "").strip()
            self._capture("title", tag)
        elif tag == "h3" and not self._buffers["title"]:
            self._capture("h3_title", tag)
        elif tag == "small" and ("grey" in classes or "h3" in self._stack):
            self._capture("original_title", tag)
        elif (tag == "small" and "fade" in classes) or "rating" in classes:
            self._capture("rating", tag)
        elif "rank" in classes:
            self._capture("rank", tag)
        elif tag == "p" and (
            "subjectSummary" in classes
            or "info" in classes
            or ("rateInfo" not in classes and not self._buffers["summary"] and not self._captures)
        ):
            self._capture("summary", tag)

        if tag not in VOID_TAGS:
            self._stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self._stack:
            return
        if self._in_item:
            for index in range(len(self._captures) - 1, -1, -1):
                if self._captures[index][1] == tag:
                    del self._captures[index:]
                    break
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index] == tag:
                del self._stack[index:]
                break
        if self._in_item and tag == "li" and "li" not in self._stack:
            self._finish_item()
        if not self._stack:
            self._in_item = False

    def handle_data(self, data: str) -> None:
        if not self._in_item:
            return
        self._text_parts.append(data)
        for kind, _tag in self._captures:
            self._buffers[kind].append(data)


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
    """Parse a Bangumi rank page artifact into ranking records."""
    html_parser = _BrowserHTMLParser()
    html_parser.feed(raw_bytes.decode("utf-8", errors="ignore"))
    html_parser.close()

    site_id = artifact.site_id
    task_id = artifact.task_id
    now = datetime.now(UTC)
    board = "rank"
    seen: set[str] = set()
    records: list[Record] = []

    for item in html_parser.items:
        subject_id = str(item["subject_id"]).strip()
        if not subject_id:
            continue
        entity_key = f"bgm:subject:{subject_id}"
        if entity_key in seen:
            continue
        seen.add(entity_key)

        rank_match = INT_RE.search(str(item["rank"]))
        rank = int(rank_match.group(0).replace(",", "")) if rank_match else len(records) + 1
        rating_match = FLOAT_RE.search(str(item["rating"]))
        rating = float(rating_match.group(0)) if rating_match else 0.0
        count_match = RATING_COUNT_RE.search(str(item["text"]))
        rating_count = int(count_match.group(1).replace(",", "")) if count_match else 0
        original_title = str(item["original_title"])
        title = str(item["title"]) or str(item["title_attr"])
        if not title:
            h3_title = str(item["h3_title"])
            if original_title and h3_title.endswith(original_title):
                h3_title = h3_title[: -len(original_title)].strip()
            title = h3_title or original_title

        data = {
            "board": board,
            "rank": rank,
            "title": title,
            "url": f"{BASE_URL}/subject/{subject_id}",
            "metric_name": "rating",
            "metric_value": rating,
            "summary": str(item["summary"]),
            "tags": ["anime", board],
            "extra": {
                "original_title": original_title,
                "rating_count": rating_count,
                "subject_id": subject_id,
                "rating_missing": rating_match is None,
            },
        }
        records.append(_make_record(artifact, site_id, task_id, entity_key, data, now))

    return PluginResult(records=records)
