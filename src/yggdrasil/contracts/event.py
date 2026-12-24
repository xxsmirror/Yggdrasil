"""Event — read-only audit, telemetry, and alerting record.

Events NEVER trigger workers. Only :class:`~yggdrasil.contracts.task.Task`
drives execution.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

EventType = Literal[
    "task_created",
    "task_succeeded",
    "task_failed",
    "task_dead_letter",
    "diff_detected",
    "artifact_saved",
    "circuit_open",
    "custom",
]
Severity = Literal["info", "warning", "error", "critical"]


class Event(BaseModel):
    """Read-only audit, telemetry, and alerting record."""

    model_config = ConfigDict(extra="forbid")

    event_id: str
    event_type: EventType
    severity: Severity = "info"
    site_id: str
    task_id: str | None = None
    message: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
