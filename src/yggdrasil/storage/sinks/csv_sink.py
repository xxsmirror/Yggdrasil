"""CsvSink — flatten :class:`Record` batches into a tabular CSV file.

Pure standard library (``csv`` only). The file is always written with
``encoding="utf-8-sig"`` so that double-clicking the produced ``.csv`` in
Windows Excel opens the Chinese / multi-byte content without garbling.

Headers are collected automatically from the union of every record's
``data`` keys, and the core metadata columns (``entity_key``,
``extracted_at`` and friends) are always preserved in a stable order so the
business key and extraction timestamp are never lost when the table is opened
in a spreadsheet.
"""

from __future__ import annotations

import csv
from collections.abc import Sequence
from pathlib import Path

from yggdrasil.contracts.record import Record

# Core metadata columns always present (kept first, in this stable order).
_META_COLUMNS: tuple[str, ...] = (
    "record_id",
    "site_id",
    "task_id",
    "artifact_id",
    "schema_id",
    "schema_version",
    "entity_key",
    "content_hash",
    "extracted_at",
)


class CsvSink:
    """Write a batch of records to a single flat ``.csv`` table."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _headers(self, records: Sequence[Record]) -> list[str]:
        data_keys: list[str] = []
        seen: set[str] = set()
        for record in records:
            for key in record.data:
                if key not in seen:
                    seen.add(key)
                    data_keys.append(key)
        return [*_META_COLUMNS, *data_keys]

    def _row(self, record: Record, headers: list[str]) -> list[str]:
        meta = {
            "record_id": record.record_id,
            "site_id": record.site_id,
            "task_id": record.task_id,
            "artifact_id": record.artifact_id or "",
            "schema_id": record.schema_id,
            "schema_version": record.schema_version,
            "entity_key": record.entity_key,
            "content_hash": record.content_hash,
            "extracted_at": record.extracted_at.isoformat(),
        }
        row = [str(meta.get(col, "")) for col in _META_COLUMNS]
        row += [str(record.data.get(col, "")) for col in headers[len(_META_COLUMNS):]]
        return row

    def write(self, records: Sequence[Record]) -> None:
        """Write ``records`` to ``self.path`` as a UTF-8-SIG CSV table."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        headers = self._headers(records)
        # utf-8-sig prepends the BOM so Windows Excel reads multibyte text cleanly.
        with self.path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            for record in records:
                writer.writerow(self._row(record, headers))
