"""Contract tests: manifest validation and capability gating (Baseline D runtime)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.errors import CapabilityNotDeclaredError
from yggdrasil.contracts.plugin import SiteManifest


def _manifest(capabilities: list[str]) -> SiteManifest:
    return SiteManifest(
        site_id="demo",
        name="Demo",
        version="1.0",
        mode="lite",
        workers=["watch"],
        capabilities=capabilities,
        external_bins=[],
        rate_limit={"requests_per_minute": 30, "max_concurrency": 2},
        default_sinks=["json"],
        export={
            "entry_worker": "watch",
            "entry_action": "poll",
            "default_sink": "json",
            "extra_assets": [],
        },
    )


def test_manifest_valid() -> None:
    m = _manifest(["http"])
    assert m.site_id == "demo"
    assert m.capabilities == ["http"]
    assert m.rate_limit.requests_per_minute == 30


def test_manifest_requires_non_empty_workers() -> None:
    with pytest.raises(ValidationError):
        SiteManifest(
            site_id="demo",
            name="Demo",
            version="1.0",
            mode="lite",
            workers=[],
            capabilities=[],
            external_bins=[],
            rate_limit={"requests_per_minute": 30, "max_concurrency": 2},
            default_sinks=[],
            export={
                "entry_worker": "watch",
                "entry_action": "poll",
                "default_sink": "json",
            },
        )


def test_manifest_rejects_duplicate_capabilities() -> None:
    with pytest.raises(ValidationError):
        _manifest(["http", "http"])


def test_baseline_d_runtime_fence_undeclared_browser() -> None:
    """A plugin declaring only ``http`` calling ``ctx.browser`` MUST raise."""
    ctx = GatedCapabilityContext(declared=["http"])
    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser


def test_baseline_d_runtime_fence_declared_http_ok() -> None:
    ctx = GatedCapabilityContext(declared=["http"])
    assert ctx.http.name == "http"


def test_unknown_capability_name_raises_attribute_error() -> None:
    ctx = GatedCapabilityContext(declared=["http"])
    with pytest.raises(AttributeError):
        _ = ctx.not_a_capability
