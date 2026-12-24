"""Task — the sole scheduling primitive driving all workers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

WorkerType = Literal["watch", "graph", "media"]
TaskStatus = Literal[
    "pending", "leased", "succeeded", "retry_wait", "dead_letter", "cancelled"
]

MAX_ERROR_CHARS = 1000


class Task(BaseModel):
    """The sole scheduling primitive driving all workers."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    site_id: str
    worker_type: WorkerType
    action: str
    target_url: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str
    priority: int = Field(default=50, ge=0, le=100)
    status: TaskStatus = "pending"
    attempt: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=3, ge=1)
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    next_run_at: datetime
    parent_task_id: str | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("last_error")
    @classmethod
    def _truncate_last_error(cls, v: str | None) -> str | None:
        """Truncate stored error summaries to MAX_ERROR_CHARS characters."""
        if v is None:
            return v
        return v[:MAX_ERROR_CHARS]
