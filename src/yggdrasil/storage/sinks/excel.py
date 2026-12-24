"""ExcelSink — write :class:`Record` batches to a tidy ``.xlsx`` workbook.

``openpyxl`` is imported **lazily** (only inside :meth:`ExcelSink.write`) so
the module imports cleanly even when the ``[excel]`` optional dependency group
is not installed. When the group is missing, a clear :class:`RuntimeError`
explains how to install it instead of a cryptic ``ModuleNotFoundError``.

The produced workbook has a bold, frozen header row and sensible auto-fit
column widths so it opens readably in Excel / LibreOffice without manual
tweaks.
"""

from __future__ import annotations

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

# Re-exported here so callers can catch the specific error type.
_MISSING_EXCEL_MESSAGE = (
    "openpyxl is required for ExcelSink but is not installed. "
    "Install it with: pip install yggdrasil[excel] (or `pip install openpyxl`)."
)


class ExcelSink:
    """Write records to a single-sheet ``.xlsx`` workbook."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @staticmethod
    def _headers(records: Sequence[Record]) -> list[str]:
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
        """Write ``records`` to ``self.path`` as an ``.xlsx`` workbook."""
        try:
            import openpyxl  # type: ignore[import-not-found]
            from openpyxl.styles import Font  # type: ignore[import-not-found]
            from openpyxl.utils import get_column_letter  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - exercised via import guard
            raise RuntimeError(_MISSING_EXCEL_MESSAGE) from exc

        self.path.parent.mkdir(parents=True, exist_ok=True)
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "records"

        headers = self._headers(records)
        sheet.append(headers)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"

        for record in records:
            sheet.append(self._row(record, headers))

        # Auto-fit column widths based on the longest value in each column.
        for col_idx, header in enumerate(headers, start=1):
            width = len(str(header))
            for row in sheet.iter_rows(min_row=2, min_col=col_idx, max_col=col_idx):
                for cell in row:
                    if cell.value is not None:
                        width = max(width, len(str(cell.value)))
            sheet.column_dimensions[get_column_letter(col_idx)].width = width + 2

        workbook.save(self.path)
