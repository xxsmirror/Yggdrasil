"""Offline end-to-end HTTP tests via httpx.MockTransport (zero real network)."""

from __future__ import annotations

import httpx
import pytest

from tests.capabilities._helpers import FakeClock, FakeSleeper
from yggdrasil.capabilities.http import HTTPClient, HTTPResponse, StreamedResponse
from yggdrasil.capabilities.retry import CircuitOpenError, NonRetryableError


def _ok_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"hello", headers={"Content-Type": "text/plain", "ETag": '"v1"'})


def test_get_returns_normalized_response() -> None:
    client = HTTPClient(transport=httpx.MockTransport(_ok_handler))
    resp = client.get("https://example.test/page")
    assert isinstance(resp, HTTPResponse)
    assert resp.status_code == 200
    assert resp.ok
    assert resp.content == b"hello"
    assert resp.content_type == "text/plain"
    assert resp.etag == '"v1"'
    assert resp.url == "https://example.test/page"
    client.close()


def test_headers_are_sanitized_on_disk_safe_structure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"",
            headers={
                "Authorization": "Bearer secret",
                "Set-Cookie": "sid=1",
                "Content-Type": "application/json",
            },
        )

    client = HTTPClient(transport=httpx.MockTransport(handler))
    resp = client.get("https://example.test/x")
    assert resp.headers["authorization"] == "***REDACTED***"
    assert resp.headers["set-cookie"] == "***REDACTED***"
    assert resp.headers["content-type"] == "application/json"
    client.close()


def test_404_raises_non_retryable_without_backoff() -> None:
    sleeper = FakeSleeper()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"nope")

    client = HTTPClient(transport=httpx.MockTransport(handler), retry={"max_attempts": 3, "base_delay": 1.0}, sleeper=sleeper)
    with pytest.raises(NonRetryableError):
        client.get("https://example.test/missing")
    assert sleeper.calls == []  # never retried a 404


def test_429_then_200_retries_and_succeeds() -> None:
    sleeper = FakeSleeper()
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] <= 2:  # fail twice, then succeed on the 3rd attempt
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, content=b"recovered")

    client = HTTPClient(
        transport=httpx.MockTransport(handler),
        retry={"max_attempts": 3, "base_delay": 2.0},
        breaker={"threshold": 10},
        sleeper=sleeper,
    )
    resp = client.get("https://example.test/flaky")
    assert resp.status_code == 200
    assert resp.content == b"recovered"
    assert state["n"] == 3
    assert sleeper.calls == [2.0, 4.0]  # backoff after attempt 1 (2s) and 2 (4s)
    client.close()


def test_repeated_403_trips_circuit_breaker() -> None:
    sleeper = FakeSleeper()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)  # blocking, non-retryable -> returned as data

    client = HTTPClient(
        transport=httpx.MockTransport(handler),
        retry={"max_attempts": 1},
        breaker={"threshold": 3, "cooldown_seconds": 60.0},
        sleeper=sleeper,
    )
    client.get("https://example.test/a")
    client.get("https://example.test/b")
    assert client.breaker_state.value != "open"  # 2 failures, threshold 3
    client.get("https://example.test/c")
    assert client.breaker_state.value == "open"
    with pytest.raises(CircuitOpenError):
        client.get("https://example.test/d")
    client.close()


def test_credential_headers_are_injected() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization", "")
        seen["cookie"] = request.headers.get("Cookie", "")
        return httpx.Response(200, content=b"ok")

    from yggdrasil.capabilities.auth import CredentialProvider

    client = HTTPClient(
        transport=httpx.MockTransport(handler),
        credentials=CredentialProvider(
            headers={"Authorization": "Bearer injected"},
            cookies={"a": "b"},
        ),
    )
    client.get("https://example.test/secured")
    assert seen["auth"] == "Bearer injected"
    assert seen["cookie"] == "a=b"
    client.close()


def test_uses_injected_clock_for_rate_limiting() -> None:
    clock = FakeClock()
    sleeper = FakeSleeper(clock)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, content=b"ok")

    # capacity 2/min -> 2 immediate, then must wait ~30s for the 3rd token.
    client = HTTPClient(
        transport=httpx.MockTransport(handler),
        requests_per_minute=2,
        max_concurrency=2,
        retry={"max_attempts": 1},
        breaker={"threshold": 100},
        clock=clock,
        sleeper=sleeper,
    )
    client.get("https://example.test/1")
    client.get("https://example.test/2")
    client.get("https://example.test/3")
    assert calls["n"] == 3
    assert sleeper.calls and sleeper.calls[0] == pytest.approx(30.0, rel=1e-6)
    client.close()


# --------------------------------------------------------------------------
# Slice 6A — TLS fingerprint impersonation (curl_cffi) + unified streaming
# --------------------------------------------------------------------------


class _FakeCurlCffi:
    """Offline stand-in for ``curl_cffi.requests`` (no real TLS/network)."""

    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self._status = status
        self._body = body
        self._headers = headers
        self.calls: list[dict[str, object]] = []

    def request(self, method, url, *, headers=None, cookies=None, data=None,
                params=None, timeout=None, impersonate=None):
        self.calls.append({"method": method, "url": url, "impersonate": impersonate,
                           "cookies": cookies})
        return _FakeResponse(self._status, self._body, self._headers, url)

    def get(self, url, *, headers=None, cookies=None, impersonate=None, timeout=None,
            stream=True, params=None):
        self.calls.append({"method": "GET", "url": url, "impersonate": impersonate,
                           "cookies": cookies, "stream": stream})
        return _FakeStreamResponse(self._status, self._body, self._headers, url)


class _FakeResponse:
    def __init__(self, status, body, headers, url):
        self.status_code = status
        self.content = body
        self.headers = headers
        self.url = url


class _FakeStreamResponse(_FakeResponse):
    def iter_content(self, chunk_size):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def close(self):
        return None


def test_impersonate_routes_through_curl_cffi_without_import() -> None:
    fake = _FakeCurlCffi(200, b"impersonated", {"Content-Type": "text/plain"})
    client = HTTPClient(impersonate_transport=fake, retry={"max_attempts": 1})
    resp = client.get("https://example.test/secure", impersonate="chrome")
    assert resp.status_code == 200
    assert resp.content == b"impersonated"
    assert fake.calls[0]["impersonate"] == "chrome"
    client.close()


def test_impersonate_missing_curl_cffi_raises_clear_runtime_error(monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def _blocked(name, *args, **kwargs):
        if name == "curl_cffi" or name.startswith("curl_cffi."):
            raise ImportError("No module named 'curl_cffi'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked)
    client = HTTPClient(retry={"max_attempts": 1})
    with pytest.raises(RuntimeError, match="curl_cffi is not installed"):
        client.get("https://example.test/x", impersonate="chrome")
    client.close()


def test_impersonate_still_sanitizes_response_headers() -> None:
    fake = _FakeCurlCffi(
        200, b"ok",
        {"Authorization": "Bearer secret", "Set-Cookie": "sid=1", "Content-Type": "text/plain"},
    )
    client = HTTPClient(impersonate_transport=fake, retry={"max_attempts": 1})
    resp = client.get("https://example.test/secured", impersonate="chrome")
    assert resp.headers["authorization"] == "***REDACTED***"
    assert resp.headers["set-cookie"] == "***REDACTED***"
    assert resp.headers["content-type"] == "text/plain"
    client.close()


def test_stream_get_returns_sanitized_chunked_envelope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"0123456789",
            headers={"Content-Type": "text/plain", "Set-Cookie": "sid=1"},
        )

    client = HTTPClient(transport=httpx.MockTransport(handler), retry={"max_attempts": 1})
    stream = client.stream_get("https://example.test/big", chunk_size=4)
    assert isinstance(stream, StreamedResponse)
    assert stream.status_code == 200
    assert stream.headers["content-type"] == "text/plain"
    assert stream.headers["set-cookie"] == "***REDACTED***"
    assert b"".join(stream.iter_chunks(4)) == b"0123456789"
    client.close()


def test_stream_get_impersonate_uses_curl_cffi_streaming() -> None:
    fake = _FakeCurlCffi(200, b"abcdefghij", {"Content-Type": "application/octet-stream"})
    client = HTTPClient(impersonate_transport=fake, retry={"max_attempts": 1})
    stream = client.stream_get("https://example.test/big", impersonate="chrome", chunk_size=3)
    assert stream.status_code == 200
    assert b"".join(stream.iter_chunks(3)) == b"abcdefghij"
    client.close()
