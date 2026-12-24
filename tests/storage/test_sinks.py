"""Sink tests — JsonlSink and MarkdownSink (pure stdlib)."""
from __future__ import annotations

import json
from pathlib import Path

from yggdrasil.contracts.record import Record
from yggdrasil.storage.sinks import JsonlSink, MarkdownSink, Sink

T0 = "2026-01-01T00:00:00+00:00"


def _record(record_id: str) -> Record:
    return Record(
        record_id=record_id, site_id="demo", task_id="task1", artifact_id=None,
        schema_id="docs.article", schema_version="1.0", entity_key="k",
        content_hash="a" * 64, data={"title": record_id},
        extracted_at=__import__("datetime").datetime.fromisoformat(T0),
    )


def test_jsonl_sink_writes_one_json_per_line(tmp_path: Path) -> None:
    sink = JsonlSink(tmp_path / "out.jsonl")
    sink.write([_record("r1"), _record("r2")])
    lines = tmp_path / "out.jsonl"
    assert lines.exists()
    rows = [json.loads(line) for line in lines.read_text(encoding="utf-8").splitlines()]
    assert [r["record_id"] for r in rows] == ["r1", "r2"]
    assert rows[0]["data"] == {"title": "r1"}


def test_jsonl_sink_is_a_sink(tmp_path: Path) -> None:
    assert isinstance(JsonlSink(tmp_path / "x.jsonl"), Sink)


def test_markdown_sink_writes_sections(tmp_path: Path) -> None:
    sink = MarkdownSink(tmp_path / "out.md")
    sink.write([_record("r1")])
    text = (tmp_path / "out.md").read_text(encoding="utf-8")
    assert "## r1" in text
    assert "site_id: demo" in text
    assert "- title: r1" in text


def test_markdown_sink_is_a_sink(tmp_path: Path) -> None:
    assert isinstance(MarkdownSink(tmp_path / "x.md"), Sink)
