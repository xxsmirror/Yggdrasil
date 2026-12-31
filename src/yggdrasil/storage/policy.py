"""Storage lifecycle policies — pure dataclass-driven configuration.

Defines three built-in retention tiers and global space-protection limits.
Policies resolve by ``schema_id`` and ``site_id`` overrides without embedding
any site-specific business logic in core code.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

POLICY_DAILY_LOSSLESS = "daily_lossless"
POLICY_HIGH_FREQ_DECAY = "high_freq_decay"
POLICY_TEXT_ARCHIVE = "text_archive"


@dataclass(frozen=True)
class MinSignalFilterConfig:
    """Placeholder config for text-archive signal filtering (off by default)."""

    enabled: bool = False
    min_score: float | None = None
    min_chars: int | None = None


@dataclass(frozen=True)
class RetentionPolicy:
    """Lifecycle policy for one dataset class (pure declarative data)."""

    name: str
    hot_days: int
    warm_days: int | None = None
    cold_mode: str = "monthly_zstd_archive"
    lossless_cold: bool = False
    daily_detail_cold: bool = False
    weekly_summary: bool = False
    monthly_summary: bool = False
    downsample_warm: bool = False
    min_signal_filter: MinSignalFilterConfig = field(
        default_factory=MinSignalFilterConfig
    )

    def __post_init__(self) -> None:
        if self.hot_days <= 0:
            raise ValueError(f"hot_days must be > 0 for policy {self.name!r}")
        if self.warm_days is not None and self.warm_days < self.hot_days:
            raise ValueError(
                f"warm_days must be >= hot_days for policy {self.name!r}"
            )


BUILTIN_POLICIES: dict[str, RetentionPolicy] = {
    POLICY_DAILY_LOSSLESS: RetentionPolicy(
        name=POLICY_DAILY_LOSSLESS,
        hot_days=90,
        cold_mode="lossless_daily_plus_monthly_summary",
        lossless_cold=True,
        daily_detail_cold=True,
        monthly_summary=True,
    ),
    POLICY_HIGH_FREQ_DECAY: RetentionPolicy(
        name=POLICY_HIGH_FREQ_DECAY,
        hot_days=14,
        warm_days=90,
        cold_mode="weekly_monthly_summary",
        weekly_summary=True,
        monthly_summary=True,
        downsample_warm=True,
    ),
    POLICY_TEXT_ARCHIVE: RetentionPolicy(
        name=POLICY_TEXT_ARCHIVE,
        hot_days=90,
        cold_mode="monthly_zstd_archive",
        lossless_cold=True,
        min_signal_filter=MinSignalFilterConfig(enabled=False),
    ),
}

DEFAULT_SCHEMA_BINDINGS: dict[str, str] = {
    "ranking.item": POLICY_DAILY_LOSSLESS,
    "ranking.intraday": POLICY_HIGH_FREQ_DECAY,
    "metric.tick": POLICY_HIGH_FREQ_DECAY,
    "comment.item": POLICY_TEXT_ARCHIVE,
    "article.item": POLICY_TEXT_ARCHIVE,
}


@dataclass(frozen=True)
class StoragePolicy:
    """Global space protection + per-schema/site retention policy registry.

    Override resolution order (first match wins):
    ``site_overrides[site_id]`` -> ``schema_overrides[schema_id]`` ->
    ``schema_bindings[schema_id]`` -> ``default_policy_name``.
    Override values may be a policy name in ``policies`` or a custom
    :class:`RetentionPolicy` instance.
    """

    normal_artifact_ttl_days: int = 14
    diagnostic_artifact_ttl_days: int = 60
    artifact_max_bytes: int = 5 * 1024**3
    succeeded_task_ttl_days: int = 30
    event_ttl_days: int = 90
    orphan_part_ttl_hours: int = 24

    policies: Mapping[str, RetentionPolicy] = field(
        default_factory=lambda: dict(BUILTIN_POLICIES)
    )
    schema_bindings: Mapping[str, str] = field(
        default_factory=lambda: dict(DEFAULT_SCHEMA_BINDINGS)
    )
    schema_overrides: Mapping[str, str | RetentionPolicy] = field(
        default_factory=dict
    )
    site_overrides: Mapping[str, str | RetentionPolicy] = field(
        default_factory=dict
    )
    default_policy_name: str = POLICY_DAILY_LOSSLESS

    def __post_init__(self) -> None:
        if self.normal_artifact_ttl_days < 0 or self.diagnostic_artifact_ttl_days < 0:
            raise ValueError("artifact TTL days must be >= 0")
        if self.artifact_max_bytes <= 0:
            raise ValueError("artifact_max_bytes must be > 0")
        if self.succeeded_task_ttl_days < 0 or self.event_ttl_days < 0:
            raise ValueError("task/event TTL days must be >= 0")
        if self.orphan_part_ttl_hours < 0:
            raise ValueError("orphan_part_ttl_hours must be >= 0")
        self._lookup_name(self.default_policy_name)

    def _lookup(self, value: str | RetentionPolicy) -> RetentionPolicy:
        if isinstance(value, RetentionPolicy):
            return value
        return self._lookup_name(value)

    def _lookup_name(self, name: str) -> RetentionPolicy:
        if name not in self.policies:
            raise ValueError(
                f"Unknown retention policy {name!r}; available: "
                f"{sorted(self.policies)}"
            )
        return self.policies[name]

    def resolve(
        self, *, schema_id: str | None = None, site_id: str | None = None
    ) -> RetentionPolicy:
        """Resolve effective :class:`RetentionPolicy` for a schema/site pair."""
        if site_id is not None and site_id in self.site_overrides:
            return self._lookup(self.site_overrides[site_id])
        if schema_id is not None and schema_id in self.schema_overrides:
            return self._lookup(self.schema_overrides[schema_id])
        if schema_id is not None and schema_id in self.schema_bindings:
            return self._lookup(self.schema_bindings[schema_id])
        return self._lookup(self.default_policy_name)

    # Alias for UI / callers that prefer the ``policy_for`` naming.
    policy_for = resolve


DEFAULT_STORAGE_POLICY = StoragePolicy()
