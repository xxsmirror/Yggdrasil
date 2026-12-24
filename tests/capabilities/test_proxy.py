"""Offline deterministic tests for proxy config + header sanitization."""

from __future__ import annotations

import pytest

from yggdrasil.capabilities.proxy import (
    proxy_from_env,
    proxy_mounts,
    resolve_proxy,
    sanitize_headers,
)


def test_proxy_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://proxy.example:8080")
    assert proxy_from_env("https") == "http://proxy.example:8080"
    assert proxy_from_env("http") is None


def test_proxy_explicit_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YGG_HTTP_PROXY", "http://env-proxy:1")
    assert resolve_proxy(http_proxy="http://explicit:2", scheme="http") == "http://explicit:2"


def test_proxy_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YGG_HTTP_PROXY", raising=False)
    monkeypatch.delenv("YGG_HTTPS_PROXY", raising=False)
    assert resolve_proxy(scheme="https") is None
    assert proxy_mounts() == {}


def test_proxy_blank_treated_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YGG_HTTPS_PROXY", "   ")
    assert proxy_from_env("https") is None


def test_proxy_mounts_both_schemes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YGG_HTTP_PROXY", "http://h:1")
    monkeypatch.setenv("YGG_HTTPS_PROXY", "http://s:2")
    mounts = proxy_mounts()
    assert mounts["http://"] == "http://h:1"
    assert mounts["https://"] == "http://s:2"


def test_sanitize_redacts_authorization_cookie_set_cookie() -> None:
    headers = {
        "Authorization": "Bearer secret-token",
        "Cookie": "session=abc",
        "Set-Cookie": "id=1",
        "Content-Type": "application/json",
        "X-Request-Id": "r-1",
    }
    clean = sanitize_headers(headers)
    assert clean["authorization"] == "***REDACTED***"
    assert clean["cookie"] == "***REDACTED***"
    assert clean["set-cookie"] == "***REDACTED***"
    assert clean["content-type"] == "application/json"
    assert clean["x-request-id"] == "r-1"


def test_sanitize_is_case_insensitive() -> None:
    clean = sanitize_headers({"aUthORiZation": "x"})
    assert clean["authorization"] == "***REDACTED***"


def test_sanitize_accepts_iterable_of_pairs() -> None:
    clean = sanitize_headers([("Cookie", "a=b"), ("Accept", "*/*")])
    assert clean["cookie"] == "***REDACTED***"
    assert clean["accept"] == "*/*"
