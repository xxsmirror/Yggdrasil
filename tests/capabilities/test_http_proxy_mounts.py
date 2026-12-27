"""Offline regression: real httpx clients must mount BaseTransport, never str."""

from __future__ import annotations

import httpx
import pytest

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.runtime.workers.media.downloader import HttpxRangeTransport


def _assert_valid_transport(transport: object) -> None:
    assert isinstance(transport, httpx.BaseTransport)
    assert callable(getattr(transport, "handle_request", None))
    assert not isinstance(transport, str)


def test_real_client_proxy_mounts_are_base_transports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """YGG_* proxies build real HTTPTransport mounts without making a request."""
    monkeypatch.setenv("YGG_HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://127.0.0.1:7897")

    client = HTTPClient()
    try:
        real = client._client
        assert isinstance(real, httpx.Client)
        _assert_valid_transport(real._transport)
        assert real._mounts
        patterns = {getattr(key, "pattern", key) for key in real._mounts}
        assert patterns == {"http://", "https://"}
        for transport in real._mounts.values():
            _assert_valid_transport(transport)
            proxy_url = getattr(transport._pool, "_proxy_url", None)
            assert getattr(proxy_url, "host", None) == b"127.0.0.1"
            assert getattr(proxy_url, "port", None) == 7897

        # stream_get reuses the same proxy-configured client (no network call).
        sends: list[httpx.Request] = []

        def _offline_send(request: httpx.Request, **_kwargs: object) -> httpx.Response:
            sends.append(request)
            raise RuntimeError("offline")

        monkeypatch.setattr(real, "send", _offline_send)
        with pytest.raises(RuntimeError, match="offline"):
            client.stream_get("https://example.test/stream")
        assert len(sends) == 1
    finally:
        client.close()


def test_injected_transport_wins_over_proxy_mounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proxy mounts must not override an injected MockTransport (offline)."""
    monkeypatch.setenv("YGG_HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://127.0.0.1:7897")

    mock = httpx.MockTransport(lambda _req: httpx.Response(200, content=b"ok"))
    client = HTTPClient(transport=mock)
    try:
        assert client._client._transport is mock
        assert not client._client._mounts
        assert client.get("https://example.test/ping").content == b"ok"
    finally:
        client.close()


def test_downloader_range_transport_proxy_mounts_are_base_transports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HttpxRangeTransport real client uses BaseTransport mounts too."""
    monkeypatch.setenv("YGG_HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://127.0.0.1:7897")

    transport = HttpxRangeTransport()
    real = transport._build_client()
    try:
        assert isinstance(real, httpx.Client)
        _assert_valid_transport(real._transport)
        patterns = {getattr(key, "pattern", key) for key in real._mounts}
        assert patterns == {"http://", "https://"}
        for mounted in real._mounts.values():
            _assert_valid_transport(mounted)
    finally:
        real.close()
