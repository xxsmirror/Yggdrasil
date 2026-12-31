"""Core metamodel tests: 5 archetypes, logical pools, manifest fields."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from yggdrasil.contracts.archetype import (
    ARCHETYPES,
    DEFAULT_ARCHETYPE,
    DEFAULT_POOL,
    resolve_archetype,
    resolve_pool,
)
from yggdrasil.contracts.plugin import SiteManifest


def _manifest(**overrides: object) -> SiteManifest:
    data: dict[str, object] = {
        "site_id": "demo",
        "name": "Demo",
        "version": "1.0",
        "mode": "lite",
        "workers": ["watch"],
        "capabilities": ["http"],
        "external_bins": [],
        "rate_limit": {"requests_per_minute": 30, "max_concurrency": 2},
        "default_sinks": ["json"],
        "export": {
            "entry_worker": "watch",
            "entry_action": "poll",
            "default_sink": "json",
            "extra_assets": [],
        },
    }
    data.update(overrides)
    return SiteManifest.model_validate(data)


def test_five_standard_archetypes_defined() -> None:
    assert ARCHETYPES == ("snapshot", "document", "event", "entity", "asset")
    assert DEFAULT_ARCHETYPE == "snapshot"
    assert DEFAULT_POOL == "default"


def test_manifest_defaults_are_legacy_compatible() -> None:
    m = _manifest()
    assert m.pool == "default"
    assert m.archetype is None
    assert m.fetch_details is False
    assert m.archetype_for("ranking.item") == "snapshot"
    assert m.archetype_for("article.item") == "document"
    assert m.archetype_for("media.file") == "asset"
    assert m.archetype_for("unknown.schema") == "snapshot"


def test_manifest_explicit_pool_archetype_and_fetch_details() -> None:
    m = _manifest(pool="daily_ranks", archetype="snapshot", fetch_details=True)
    assert m.pool == "daily_ranks"
    assert m.archetype == "snapshot"
    assert m.fetch_details is True
    assert m.archetype_for("article.item") == "snapshot"

    doc = _manifest(pool="corpus", archetype="document")
    assert doc.archetype_for("anything") == "document"


def test_manifest_rejects_unknown_archetype() -> None:
    with pytest.raises(ValidationError):
        _manifest(archetype="binary")


def test_resolve_helpers_fallback() -> None:
    assert resolve_archetype(schema_id="article.item") == "document"
    assert resolve_archetype(schema_id="ranking.item", declared="event") == "event"
    assert resolve_archetype(schema_id="custom.schema") == "snapshot"
    assert resolve_pool(schema_id="ranking.item") == "daily_ranks"
    assert resolve_pool(schema_id="article.item") == "corpus"
    assert resolve_pool(schema_id="docs.page", site_id="target_static_html") == "test_targets"
    assert resolve_pool(schema_id="docs.page", site_id="demo") == "default"
    assert resolve_pool(schema_id="ranking.item", declared="custom") == "custom"
