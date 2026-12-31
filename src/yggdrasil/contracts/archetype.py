"""Core data metamodel: five standard archetypes and logical pool defaults.

Every record belongs to exactly one **archetype** (what kind of data it is) and
one logical **pool** (which single-DB logical partition it lives in). Site
manifests may declare both explicitly; when omitted, generic schema-based
defaults keep legacy plugins working without manifest changes.
"""

from __future__ import annotations

from typing import Literal

Archetype = Literal["snapshot", "document", "event", "entity", "asset"]

ARCHETYPE_SNAPSHOT = "snapshot"
ARCHETYPE_DOCUMENT = "document"
ARCHETYPE_EVENT = "event"
ARCHETYPE_ENTITY = "entity"
ARCHETYPE_ASSET = "asset"

ARCHETYPES: tuple[str, ...] = (
    ARCHETYPE_SNAPSHOT,
    ARCHETYPE_DOCUMENT,
    ARCHETYPE_EVENT,
    ARCHETYPE_ENTITY,
    ARCHETYPE_ASSET,
)

DEFAULT_ARCHETYPE = ARCHETYPE_SNAPSHOT
DEFAULT_POOL = "default"

TEST_TARGET_SITE_PREFIX = "target_"
TEST_TARGET_POOL = "test_targets"

# Generic schema-id defaults (plugin contract inference + legacy DB backfill).
SCHEMA_ARCHETYPE_DEFAULTS: dict[str, str] = {
    "ranking.item": ARCHETYPE_SNAPSHOT,
    "ranking.intraday": ARCHETYPE_SNAPSHOT,
    "metric.tick": ARCHETYPE_SNAPSHOT,
    "article.item": ARCHETYPE_DOCUMENT,
    "comment.item": ARCHETYPE_DOCUMENT,
    "media.file": ARCHETYPE_ASSET,
}

SCHEMA_POOL_DEFAULTS: dict[str, str] = {
    "ranking.item": "daily_ranks",
    "ranking.intraday": "daily_ranks",
    "article.item": "corpus",
    "comment.item": "corpus",
}


def is_valid_archetype(value: str) -> bool:
    """Return ``True`` when ``value`` is one of the five standard archetypes."""
    return value in ARCHETYPES


def resolve_archetype(
    *, schema_id: str | None = None, declared: str | None = None
) -> str:
    """Resolve an effective archetype from an explicit declaration or schema."""
    if declared:
        return declared
    if schema_id and schema_id in SCHEMA_ARCHETYPE_DEFAULTS:
        return SCHEMA_ARCHETYPE_DEFAULTS[schema_id]
    return DEFAULT_ARCHETYPE


def resolve_pool(
    *,
    schema_id: str | None = None,
    site_id: str | None = None,
    declared: str | None = None,
) -> str:
    """Resolve an effective logical pool from declaration, site rule, or schema."""
    if declared:
        return declared
    if site_id and site_id.startswith(TEST_TARGET_SITE_PREFIX):
        return TEST_TARGET_POOL
    if schema_id and schema_id in SCHEMA_POOL_DEFAULTS:
        return SCHEMA_POOL_DEFAULTS[schema_id]
    return DEFAULT_POOL
