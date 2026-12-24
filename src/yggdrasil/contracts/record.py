"""Record — versioned, structured business data extracted from an Artifact."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SHA256_HEX_LEN = 64


class Record(BaseModel):
    """Versioned, structured business data extracted from an Artifact."""

    model_config = ConfigDict(extra="forbid")

    record_id: str
    site_id: str
    task_id: str
    artifact_id: str | None = None
    schema_id: str
    schema_version: str
    entity_key: str
    content_hash: str = Field(min_length=SHA256_HEX_LEN, max_length=SHA256_HEX_LEN)
    data: dict[str, Any]
    extracted_at: datetime
