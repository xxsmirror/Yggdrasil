"""Artifact — metadata pointer to raw acquired material stored on disk."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

SHA256_HEX_LEN = 64


class Artifact(BaseModel):
    """Metadata pointer to raw acquired material (HTML, JSON, PDF, video, ...)."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    site_id: str
    task_id: str
    source_url: str | None = None
    content_type: str
    http_status: int | None = None
    etag: str | None = None
    content_hash: str = Field(min_length=SHA256_HEX_LEN, max_length=SHA256_HEX_LEN)
    byte_size: int = Field(ge=0)
    storage_uri: str
    fetched_at: datetime
