"""Sink tests — JsonlSink and MarkdownSink (pure stdlib)."""
from __future__ import annotations

import json
from pathlib import Path

from yggdrasil.contracts.record import Record
from yggdrasil.storage.sinks import CsvSink, ExcelSink, JsonlSink, MarkdownSink, Sink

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


def test_csv_sink_writes_flat_table_with_bom(tmp_path: Path) -> None:
    sink = CsvSink(tmp_path / "out.csv")
    sink.write([_record("r1"), _record("r2")])
    raw = (tmp_path / "out.csv").read_bytes()
    # utf-8-sig prepends the BOM so Windows Excel reads multibyte text cleanly.
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    lines = [ln for ln in text.splitlines() if ln]
    assert lines[0].split(",")[:3] == ["record_id", "site_id", "task_id"]
    assert "entity_key" in lines[0]
    assert "extracted_at" in lines[0]
    assert lines[1].startswith("r1,")
    assert lines[2].startswith("r2,")


def test_csv_sink_collects_union_of_data_keys(tmp_path: Path) -> None:
    from datetime import datetime as _dt

    rec_a = Record(
        record_id="a", site_id="s", task_id="t", artifact_id=None,
        schema_id="docs.page", schema_version="1.0", entity_key="k",
        content_hash="a" * 64, data={"title": "A", "extra": "x"},
        extracted_at=_dt.fromisoformat(T0),
    )
    rec_b = Record(
        record_id="b", site_id="s", task_id="t", artifact_id=None,
        schema_id="docs.page", schema_version="1.0", entity_key="k2",
        content_hash="b" * 64, data={"title": "B"},
        extracted_at=_dt.fromisoformat(T0),
    )
    CsvSink(tmp_path / "out.csv").write([rec_a, rec_b])
    header = (tmp_path / "out.csv").read_text(encoding="utf-8-sig").splitlines()[0]
    assert "extra" in header.split(",")
    assert header.split(",").index("extra") > header.split(",").index("entity_key")


def test_csv_sink_is_a_sink(tmp_path: Path) -> None:
    assert isinstance(CsvSink(tmp_path / "x.csv"), Sink)


def test_excel_sink_writes_readable_workbook(tmp_path: Path) -> None:
    sink = ExcelSink(tmp_path / "out.xlsx")
    sink.write([_record("r1"), _record("r2")])
    path = tmp_path / "out.xlsx"
    assert path.exists() and path.stat().st_size > 0
    # Re-open with openpyxl to verify structure (bold + frozen header).
    import openpyxl

    wb = openpyxl.load_workbook(path)
    ws = wb.active
    assert ws.freeze_panes == "A2"
    assert ws["A1"].font.bold is True
    assert ws["A1"].value == "record_id"
    assert ws["A2"].value == "r1"


def test_excel_sink_is_a_sink(tmp_path: Path) -> None:
    assert isinstance(ExcelSink(tmp_path / "x.xlsx"), Sink)

