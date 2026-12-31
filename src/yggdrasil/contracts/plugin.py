"""Site plugin manifest and pure result envelopes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yggdrasil.contracts.archetype import (
    DEFAULT_POOL,
    Archetype,
    is_valid_archetype,
    resolve_archetype,
)
from yggdrasil.contracts.artifact import Artifact
from yggdrasil.contracts.record import Record


class RateLimit(BaseModel):
    """Site-level rate limiting configuration."""

    model_config = ConfigDict(extra="forbid")

    requests_per_minute: int = Field(gt=0)
    max_concurrency: int = Field(gt=0)


class ExportConfig(BaseModel):
    """Exporter entry-point and default sink configuration."""

    model_config = ConfigDict(extra="forbid")

    entry_worker: str
    entry_action: str
    default_sink: str
    extra_assets: list[str] = Field(default_factory=list)


class ScheduleSpec(BaseModel):
    """One periodic dispatch rule declared in ``manifest.yaml``.

    The scheduler is stateless: it derives an idempotency key from the current
    time bucket so the same period never dispatches twice, even across
    restarts. ``interval_seconds`` is the period granularity (>= 10s).
    """

    model_config = ConfigDict(extra="forbid")

    action: str
    worker: Literal["watch", "graph", "media"]
    interval_seconds: int = Field(ge=10)
    target_url: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=50, ge=0, le=100)
    enabled: bool = True


class SiteManifest(BaseModel):
    """Validates ``sites/<site_id>/manifest.yaml``."""

    model_config = ConfigDict(extra="forbid")

    site_id: str
    name: str
    version: str
    mode: Literal["lite", "full"]
    workers: list[str] = Field(min_length=1)
    capabilities: list[str] = Field(default_factory=list)
    external_bins: list[str] = Field(default_factory=list)
    rate_limit: RateLimit
    default_sinks: list[str] = Field(default_factory=list)
    export: ExportConfig
    schedules: list[ScheduleSpec] = Field(default_factory=list)
    proxy_mode: Literal["inherit", "direct"] = "inherit"
    pool: str = Field(default=DEFAULT_POOL, min_length=1)
    archetype: Archetype | None = None
    fetch_details: bool = False

    @field_validator("capabilities")
    @classmethod
    def _unique_capabilities(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("capabilities must be unique")
        return v

    @field_validator("archetype")
    @classmethod
    def _valid_archetype(cls, v: str | None) -> str | None:
        if v is not None and not is_valid_archetype(v):
            raise ValueError(f"unknown archetype {v!r}")
        return v

    def archetype_for(self, schema_id: str | None = None) -> str:
        """Effective archetype: manifest declaration, else schema default."""
        return resolve_archetype(schema_id=schema_id, declared=self.archetype)


class TaskSpec(BaseModel):
    """Lightweight task creation spec converted into a full Task by the worker."""

    model_config = ConfigDict(extra="forbid")

    site_id: str
    worker_type: str
    action: str
    target_url: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str
    priority: int = Field(default=50, ge=0, le=100)
    parent_task_id: str | None = None


class EventSpec(BaseModel):
    """Lightweight event creation spec."""

    model_config = ConfigDict(extra="forbid")

    event_type: str
    severity: str = "info"
    message: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class PluginResult(BaseModel):
    """Pure return envelope from plugins (no side effects)."""

    model_config = ConfigDict(extra="forbid")

    artifacts: list[Artifact] = Field(default_factory=list)
    records: list[Record] = Field(default_factory=list)
    next_tasks: list[TaskSpec] = Field(default_factory=list)
    events: list[EventSpec] = Field(default_factory=list)
