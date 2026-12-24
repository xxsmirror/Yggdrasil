"""Export sinks — pure-stdlib writers for structured records.

This package defines the :class:`Sink` protocol and ships two zero-dependency
implementations: :class:`JsonlSink` (one JSON object per line) and
:class:`MarkdownSink` (one human-readable section per record).

Heavy sinks (e.g. ``ExcelSink`` requiring ``openpyxl``) are intentionally NOT
implemented here; they land in a later slice inside their own dedicated module.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from yggdrasil.contracts.record import Record
from yggdrasil.storage.sinks.csv_sink import CsvSink
from yggdrasil.storage.sinks.excel import ExcelSink
from yggdrasil.storage.sinks.jsonl import JsonlSink
from yggdrasil.storage.sinks.markdown import MarkdownSink


@runtime_checkable
class Sink(Protocol):
    """Writes a batch of :class:`Record` objects to a destination."""

    def write(self, records: Sequence[Record]) -> None: ...


__all__ = ["CsvSink", "ExcelSink", "JsonlSink", "MarkdownSink", "Sink"]
