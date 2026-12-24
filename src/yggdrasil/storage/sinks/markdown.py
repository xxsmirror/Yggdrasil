"""MarkdownSink — human-readable one-section-per-record export (stdlib only)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from yggdrasil.contracts.record import Record


class MarkdownSink:
    """Append records to a Markdown file as one section per record."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def write(self, records: Sequence[Record]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            for record in records:
                fh.write(f"## {record.record_id}\n")
                fh.write(f"- site_id: {record.site_id}\n")
                fh.write(f"- task_id: {record.task_id}\n")
                fh.write(f"- schema: {record.schema_id} {record.schema_version}\n")
                fh.write(f"- entity_key: {record.entity_key}\n")
                fh.write(f"- content_hash: `{record.content_hash}`\n")
                fh.write("- data:\n")
                for key, value in record.data.items():
                    fh.write(f"  - {key}: {value}\n")
                fh.write(f"- extracted_at: {record.extracted_at.isoformat()}\n\n")
