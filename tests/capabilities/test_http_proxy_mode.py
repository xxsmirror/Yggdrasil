"""Offline unit tests for site-level ``proxy_mode`` (inherit vs direct)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.errors import SitePluginError
from yggdrasil.runtime.plugin_loader import build_capability_context, load_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]
SITES_ROOT = REPO_ROOT / "sites"


def _manifest_dict(**overrides):
    base = {
        "site_id": "demo_proxy",
        "name": "Demo Proxy",
        "version": "1.0",
        "mode": "full",
        "workers": ["watch"],
        "capabilities": ["http"],
        "external_bins": [],
        "rate_limit": {"requests_per_minute": 6000, "max_concurrency": 2},
        "default_sinks": ["json"],
        "export": {
            "entry_worker": "watch",
            "entry_action": "poll",
            "default_sink": "json",
            "extra_assets": [],
        },
    }
    base.update(overrides)
    return base


def _write_manifest(tmp_path: Path, **overrides) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "manifest.yaml").write_text(
        yaml.safe_dump(_manifest_dict(**overrides), allow_unicode=True),
        encoding="utf-8",
    )
    return tmp_path


class _FakeCurlStreamResponse:
    def __init__(self) -> None:
        self.status_code = 200
        self.url = "https://book.douban.com/chart"
        self.headers = {"Content-Type": "text/html"}
        self.content = b"stream-body"

    def iter_content(self, chunk_size):
        yield self.content

    def close(self):
        pass


class _RecordingImpersonateCaller:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def request(self, method, url, **kwargs):
        self.calls.append({"kind": "request", "method": method, "url": url, **kwargs})
        return _FakeCurlStreamResponse()

    def get(self, url, **kwargs):
        self.calls.append({"kind": "get", "url": url, **kwargs})
        return _FakeCurlStreamResponse()


def test_manifest_proxy_mode_default_direct_and_invalid(tmp_path: Path) -> None:
    base = _write_manifest(tmp_path / "default")
    assert load_manifest(base.parent, base.name).proxy_mode == "inherit"

    direct_dir = tmp_path / "direct_site"
    direct_dir.mkdir()
    _write_manifest(direct_dir, proxy_mode="direct")
    assert load_manifest(tmp_path, "direct_site").proxy_mode == "direct"

    bad_dir = tmp_path / "bad_site"
    bad_dir.mkdir()
    _write_manifest(bad_dir, proxy_mode="sometimes")
    with pytest.raises(SitePluginError):
        load_manifest(tmp_path, "bad_site")


def test_douban_rank_manifest_declares_direct_proxy() -> None:
    manifest = load_manifest(SITES_ROOT, "douban_rank")
    assert manifest.proxy_mode == "direct"


def test_httpx_direct_ignores_ygg_and_standard_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YGG_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:18081")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18081")

    direct = HTTPClient(proxy_mode="direct")
    inherit = HTTPClient(proxy_mode="inherit")
    try:
        assert direct.proxy_mode == "direct"
        assert direct._client._trust_env is False
        assert len(direct._client._mounts) == 0
        assert direct._mounts == {}

        assert inherit.proxy_mode == "inherit"
        assert inherit._client._trust_env is True
    finally:
        direct.close()
        inherit.close()


def test_httpx_direct_ignores_explicit_proxy_and_invalid_mode_raises() -> None:
    direct = HTTPClient(
        proxy_mode="direct", http_proxy="http://127.0.0.1:1", https_proxy="http://127.0.0.1:1"
    )
    try:
        assert len(direct._client._mounts) == 0
    finally:
        direct.close()
    with pytest.raises(ValueError, match="proxy_mode"):
        HTTPClient(proxy_mode="bogus")  # type: ignore[arg-type]


def test_curl_cffi_direct_disables_env_proxy_on_request_and_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://127.0.0.1:18080")
    fake = _RecordingImpersonateCaller()
    client = HTTPClient(proxy_mode="direct", impersonate_transport=fake)
    try:
        resp = client.get("https://book.douban.com/chart", impersonate="chrome")
        assert resp.status_code == 200
        assert fake.calls[0]["impersonate"] == "chrome"
        assert fake.calls[0]["proxies"] == {"http": "", "https": "", "all": ""}

        streamed = client.stream_get(
            "https://book.douban.com/chart", impersonate="chrome", chunk_size=4
        )
        assert b"".join(streamed.iter_chunks(4)) == b"stream-body"
        streamed.close()
        assert fake.calls[1]["kind"] == "get"
        assert fake.calls[1]["proxies"] == {"http": "", "https": "", "all": ""}
    finally:
        client.close()


class _StrictFakeCurl:
    """Strict signature (no **kwargs, no proxies) for legacy inherit callers."""

    def __init__(self) -> None:
        self.seen = 0

    def request(
        self, method, url, *, headers=None, cookies=None, data=None,
        params=None, timeout=None, impersonate=None,
    ):
        self.seen += 1
        return _FakeCurlStreamResponse()


def test_curl_cffi_inherit_without_mounts_keeps_legacy_kwargs() -> None:
    fake = _StrictFakeCurl()
    client = HTTPClient(proxy_mode="inherit", impersonate_transport=fake)
    try:
        client.get("https://example.test/a", impersonate="chrome")
        assert fake.seen == 1
    finally:
        client.close()


def test_plugin_loader_injects_manifest_proxy_mode_into_http_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18080")
    manifest_dir = _write_manifest(tmp_path, proxy_mode="direct")
    manifest = load_manifest(manifest_dir.parent, manifest_dir.name)
    ctx = build_capability_context(manifest)
    http = ctx.http  # type: ignore[union-attr]
    try:
        assert http.proxy_mode == "direct"
        assert http._client._trust_env is False
        assert len(http._client._mounts) == 0
    finally:
        http.close()
