"""Unified HTTP capability client.

A thin, deterministic wrapper around ``httpx`` that chains together the
shared capabilities: proxy resolution, rate limiting, exponential-backoff
retry, and a site-level circuit breaker. ``httpx`` itself is imported
lazily so the module loads even when the ``[http]`` optional group is not
installed; the transport is injectable so tests mount an
``httpx.MockTransport`` and run fully offline.

This module MUST NOT import ``playwright`` / ``browser`` or ``storage``
(per ``docs/rules/10-architecture.md``).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from yggdrasil.capabilities.auth import CredentialProvider
from yggdrasil.capabilities.proxy import proxy_mounts, sanitize_headers
from yggdrasil.capabilities.rate_limit import (
    Clock,
    RateLimiter,
    Sleeper,
    utc_now,
)
from yggdrasil.capabilities.retry import (
    CircuitBreaker,
    CircuitState,
    NonRetryableError,
    RetryableError,
    RetryPolicy,
    is_retryable_status,
)


class HTTPResponse(BaseModel):
    """Normalized, storage-friendly HTTP response envelope."""

    model_config = ConfigDict(extra="forbid")

    url: str
    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    content: bytes = b""
    etag: str | None = None
    content_type: str | None = None

    @property
    def ok(self) -> bool:
        """True for 2xx responses."""
        return 200 <= self.status_code < 300


def _lazy_httpx() -> Any:
    """Import httpx lazily so the module loads without the [http] group."""
    import httpx

    return httpx


def _extract_etag(headers: Any) -> str | None:
    for key, value in (headers or {}).items():
        if str(key).lower() == "etag":
            return str(value)
    return None


def _content_type(headers: Any) -> str | None:
    for key, value in (headers or {}).items():
        if str(key).lower() == "content-type":
            return str(value)
    return None


class HTTPClient:
    """Site-scoped HTTP client chaining proxy + rate limit + retry + breaker.

    Parameters
    ----------
    rate_limit:
        Per-site ``(requests_per_minute, max_concurrency)`` limiter config.
    retry:
        Backoff policy kwargs (``max_attempts``, ``base_delay``, ``jitter``).
    breaker:
        Circuit-breaker kwargs (``threshold``, ``cooldown_seconds``).
    transport:
        An ``httpx.BaseTransport`` (tests pass ``httpx.MockTransport``) or a
        ready ``httpx.Client``. When omitted, a real client is built lazily.
    """

    def __init__(
        self,
        *,
        requests_per_minute: int = 60,
        max_concurrency: int = 4,
        transport: Any | None = None,
        retry: dict[str, Any] | None = None,
        breaker: dict[str, Any] | None = None,
        http_proxy: str | None = None,
        https_proxy: str | None = None,
        credentials: CredentialProvider | None = None,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
    ) -> None:
        self._rate_limiter = RateLimiter(
            requests_per_minute, max_concurrency, clock=clock, sleeper=sleeper
        )
        self._retry_policy = RetryPolicy(
            **(retry or {}), sleeper=sleeper, clock=clock
        )
        self._breaker = CircuitBreaker(**(breaker or {}), clock=clock, sleeper=sleeper)
        self._mounts = proxy_mounts(http_proxy=http_proxy, https_proxy=https_proxy)
        self._credentials = credentials or CredentialProvider()
        self._clock = clock or utc_now
        self._sleeper = sleeper
        self._owns_client = transport is None
        self._client = self._build_client(transport)

    def _build_client(self, transport: Any | None) -> Any:
        httpx = _lazy_httpx()
        if transport is not None:
            return httpx.Client(transport=transport, mounts=self._mounts or None)
        return httpx.Client(mounts=self._mounts or None)

    def close(self) -> None:
        """Release the underlying httpx client (no-op for injected transports)."""
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> HTTPClient:  # noqa: PYI034 - returns self by design
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def breaker_state(self) -> CircuitState:
        """Expose the circuit-breaker state for observability/tests."""
        return self._breaker.state

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = 30.0,
    ) -> HTTPResponse:
        """Issue a GET request through the full capability chain."""
        return self.request("GET", url, headers=headers, cookies=cookies, params=params, timeout=timeout)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        content: bytes | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = 30.0,
    ) -> HTTPResponse:
        """Send a request, returning a normalized :class:`HTTPResponse`.

        Flow: breaker gate -> rate-limit + concurrency acquire -> retry loop
        -> breaker record -> concurrency release. Transport-level errors
        (timeouts, connection failures) are retried with backoff; HTTP 429/5xx
        are retried; HTTP 404 (and other non-retryable statuses) raise
        :class:`NonRetryableError`; blocking 403/429 and auth failures feed
        the circuit breaker; an open breaker raises
        :class:`CircuitOpenError` before any network call.
        """
        merged_headers = self._credentials.auth_headers()
        if headers:
            merged_headers.update(headers)
        # Fold credentials cookies into a single Cookie header (avoids the
        # deprecated per-request cookies= argument on httpx).
        cookie_pairs = list(self._credentials.cookies().items())
        if cookies:
            cookie_pairs = [*cookie_pairs, *cookies.items()]
        if cookie_pairs:
            merged_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookie_pairs)

        self._breaker.before_request()
        self._rate_limiter.acquire()
        try:
            return self._retry_policy.execute(
                lambda: self._attempt(
                    method, url, merged_headers, content, params, timeout
                ),
                retryable=self._is_retryable,
            )
        finally:
            self._rate_limiter.release()

    def _is_retryable(self, exc: Exception) -> bool:
        """Classify an exception for the retry policy."""
        if isinstance(exc, NonRetryableError):
            return False
        status = getattr(exc, "status_code", None)
        if status is not None:
            return is_retryable_status(int(status))
        return True

    def _attempt(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        content: bytes | None,
        params: dict[str, Any] | None,
        timeout: float | None,
    ) -> HTTPResponse:
        """Perform one transport attempt and fold its outcome into the breaker."""
        try:
            response = self._client.request(
                method,
                url,
                headers=headers,
                content=content,
                params=params,
                timeout=timeout,
            )
        except Exception:
            self._breaker.record_result(status=None)
            raise

        resp_headers = dict(response.headers.items()) if hasattr(response.headers, "items") else dict(response.headers or {})
        normalized = HTTPResponse(
            url=str(response.url),
            status_code=int(response.status_code),
            headers=sanitize_headers(resp_headers),
            content=response.content if isinstance(response.content, bytes) else bytes(response.content or b""),
            etag=_extract_etag(response.headers),
            content_type=_content_type(response.headers),
        )

        status = normalized.status_code
        # 403/429 and auth-expiry (401) feed the breaker; everything else
        # resets the consecutive-failure counter on a success.
        auth_failure = status == 401
        self._breaker.record_result(status=status, auth_failure=auth_failure)

        if status == 404:
            raise NonRetryableError(f"404 Not Found: {url}")
        if is_retryable_status(status):
            raise RetryableError(f"retryable status {status} for {url}")
        return normalized
