"""Offline tests for the site plugin loader + capability gating assembly."""

from __future__ import annotations

from pathlib import Path

import pytest

from yggdrasil.contracts.errors import CapabilityNotDeclaredError, SitePluginError
from yggdrasil.runtime.plugin_loader import (
    build_capability_context,
    load_and_assemble,
    load_manifest,
    load_plugin,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_SITES = REPO_ROOT / "sites"


def _write_plugin(base: Path, *, mode: str, capabilities: list[str]) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.yaml").write_text(
        "\n".join(
            [
                f"site_id: {base.name}",
                "name: Temp",
                'version: "1.0"',
                f"mode: {mode}",
                "workers: [watch]",
                f"capabilities: [{', '.join(capabilities)}]",
                "external_bins: []",
                "rate_limit:",
                "  requests_per_minute: 30",
                "  max_concurrency: 2",
                "default_sinks: [json]",
                "export:",
                "  entry_worker: watch",
                "  entry_action: poll",
                "  default_sink: json",
                "  extra_assets: []",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (base / "parser.py").write_text(
        "from yggdrasil.contracts.plugin import PluginResult\n"
        "def run(ctx, task):\n"
        "    return PluginResult()\n",
        encoding="utf-8",
    )
    if mode == "full":
        (base / "connector.py").write_text(
            "def connect():\n    return object()\n",
            encoding="utf-8",
        )


def test_load_template_manifest() -> None:
    manifest = load_manifest(TEMPLATE_SITES, "_template")
    assert manifest.site_id == "_template"
    assert manifest.mode == "lite"
    assert "http" in manifest.capabilities
    assert manifest.rate_limit.requests_per_minute == 30


def test_load_template_plugin_lite_has_no_connector() -> None:
    plugin = load_plugin(TEMPLATE_SITES, "_template")
    assert plugin["manifest"].mode == "lite"
    assert plugin["connector"] is None
    assert hasattr(plugin["parser"], "run")


def test_missing_manifest_raises(tmp_path: Path) -> None:
    with pytest.raises(SitePluginError):
        load_manifest(tmp_path, "does_not_exist")


def test_full_mode_requires_connector(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "fullsite", mode="full", capabilities=["http"])
    plugin = load_plugin(tmp_path, "fullsite")
    assert plugin["connector"] is not None
    assert hasattr(plugin["connector"], "connect")


def test_lite_mode_missing_connector_is_fine(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "litesite", mode="lite", capabilities=["http"])
    plugin = load_plugin(tmp_path, "litesite")
    assert plugin["connector"] is None


def test_full_mode_missing_connector_raises(tmp_path: Path) -> None:
    base = tmp_path / "brokenfull"
    base.mkdir()
    (base / "manifest.yaml").write_text(
        "site_id: brokenfull\nname: B\nversion: '1.0'\nmode: full\nworkers: [watch]\n"
        "capabilities: [http]\nexternal_bins: []\nrate_limit:\n  requests_per_minute: 30\n"
        "  max_concurrency: 2\ndefault_sinks: [json]\nexport:\n  entry_worker: watch\n"
        "  entry_action: poll\n  default_sink: json\nextra_assets: []\n",
        encoding="utf-8",
    )
    (base / "parser.py").write_text("def run(ctx, task): pass\n", encoding="utf-8")
    with pytest.raises(SitePluginError):
        load_plugin(tmp_path, "brokenfull")


def test_full_mode_parser_is_optional(tmp_path: Path) -> None:
    """A full plugin with NO parser.py loads fine (parser is None, connector drives)."""
    base = tmp_path / "nofullparser"
    base.mkdir()
    (base / "manifest.yaml").write_text(
        "site_id: nofullparser\nname: N\nversion: '1.0'\nmode: full\nworkers: [watch]\n"
        "capabilities: [http]\nexternal_bins: []\nrate_limit:\n  requests_per_minute: 30\n"
        "  max_concurrency: 2\ndefault_sinks: [json]\nexport:\n  entry_worker: watch\n"
        "  entry_action: poll\n  default_sink: json\n  extra_assets: []\n",
        encoding="utf-8",
    )
    (base / "connector.py").write_text("def connect():\n    return object()\n", encoding="utf-8")
    plugin = load_plugin(tmp_path, "nofullparser")
    assert plugin["parser"] is None
    assert plugin["connector"] is not None
    assert hasattr(plugin["connector"], "connect")


def test_lite_mode_missing_parser_raises(tmp_path: Path) -> None:
    """Lite sites still REQUIRE parser.py (the relaxation is full-only)."""
    base = tmp_path / "litebroken"
    base.mkdir()
    (base / "manifest.yaml").write_text(
        "site_id: litebroken\nname: L\nversion: '1.0'\nmode: lite\nworkers: [watch]\n"
        "capabilities: [http]\nexternal_bins: []\nrate_limit:\n  requests_per_minute: 30\n"
        "  max_concurrency: 2\ndefault_sinks: [json]\nexport:\n  entry_worker: watch\n"
        "  entry_action: poll\n  default_sink: json\n  extra_assets: []\n",
        encoding="utf-8",
    )
    with pytest.raises(SitePluginError, match="parser.py is required"):
        load_plugin(tmp_path, "litebroken")


def test_invalid_manifest_raises(tmp_path: Path) -> None:
    base = tmp_path / "badmanifest"
    base.mkdir()
    (base / "manifest.yaml").write_text("site_id: x\nname: X\nversion: '1.0'\n", encoding="utf-8")
    with pytest.raises(SitePluginError):
        load_manifest(tmp_path, "badmanifest")


def test_assembled_context_allows_declared_http(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "ctxhttp", mode="lite", capabilities=["http"])
    _, _, ctx = load_and_assemble(tmp_path, "ctxhttp")
    handle = ctx.http
    assert handle is not None  # real HTTPClient wired in, not placeholder


def test_assembled_context_blocks_undeclared_browser(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "nobrowser", mode="lite", capabilities=["http"])
    _, _, ctx = load_and_assemble(tmp_path, "nobrowser")
    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser


def test_assembled_context_blocks_undeclared_rate_limit(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "norl", mode="lite", capabilities=["http"])
    _, _, ctx = load_and_assemble(tmp_path, "norl")
    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.rate_limit


def test_artifact_writer_requires_injected_callback(tmp_path: Path) -> None:
    manifest = load_manifest(TEMPLATE_SITES, "_template").model_copy(
        update={"capabilities": ["http", "artifact_writer"]}
    )
    with pytest.raises(SitePluginError):
        build_capability_context(manifest)

    calls: list[bytes] = []

    def writer(data: bytes, **_: object) -> None:
        calls.append(data)

    ctx = build_capability_context(manifest, artifact_writer=writer)
    ctx.artifact_writer(b"artifact-bytes")
    assert calls == [b"artifact-bytes"]


def test_unknown_capability_name_raises_attribute_error(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "unknown", mode="lite", capabilities=["http"])
    _, _, ctx = load_and_assemble(tmp_path, "unknown")
    with pytest.raises(AttributeError):
        _ = ctx.not_a_capability


def test_full_plugin_loads_connector_and_parser(tmp_path: Path) -> None:
    _write_plugin(tmp_path / "fullctx", mode="full", capabilities=["http", "retry"])
    plugin = load_plugin(tmp_path, "fullctx")
    assert plugin["manifest"].mode == "full"
    assert hasattr(plugin["connector"], "connect")
    _, _, ctx = load_and_assemble(tmp_path, "fullctx")
    retry = ctx.retry
    assert retry is not None  # {"policy", "breaker"} wired


# --------------------------------------------------------------------------
# Patch v1.0.1 — site_id security validation
# --------------------------------------------------------------------------


def test_invalid_site_id_rejected(tmp_path: Path) -> None:
    """site_id with path traversal must be rejected."""
    with pytest.raises(SitePluginError, match="invalid site_id"):
        load_manifest(tmp_path, "../outside")

    with pytest.raises(SitePluginError, match="invalid site_id"):
        load_manifest(tmp_path, "site/with/slashes")

    with pytest.raises(SitePluginError, match="invalid site_id"):
        load_plugin(tmp_path, "../outside")
