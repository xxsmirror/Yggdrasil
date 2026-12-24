"""Offline end-to-end HTTP tests via httpx.MockTransport (zero real network)."""

from __future__ import annotations

import httpx
import pytest

from tests.capabilities._helpers import FakeClock, FakeSleeper
from yggdrasil.capabilities.http import HTTPClient, HTTPResponse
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
