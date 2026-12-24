"""JsonlSink — append one JSON object per line (pure standard library)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from yggdrasil.contracts.record import Record


class JsonlSink:
    """Append records to a ``.jsonl`` file, one JSON object per line."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def write(self, records: Sequence[Record]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            for record in records:
                payload = {
                    "record_id": record.record_id,
                    "site_id": record.site_id,
                    "task_id": record.task_id,
                    "artifact_id": record.artifact_id,
                    "schema_id": record.schema_id,
                    "schema_version": record.schema_version,
                    "entity_key": record.entity_key,
                    "content_hash": record.content_hash,
                    "data": record.data,
                    "extracted_at": record.extracted_at.isoformat(),
                }
                fh.write(json.dumps(payload, ensure_ascii=False))
                fh.write("\n")
