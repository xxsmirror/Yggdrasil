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

import threading
from collections.abc import Callable, Iterator
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from yggdrasil.capabilities.auth import CredentialProvider
from yggdrasil.capabilities.proxy import (
    httpx_proxy_mounts,
    proxy_mounts,
    sanitize_headers,
)
from yggdrasil.capabilities.rate_limit import (
    Clock,
    RateLimiter,
    Sleeper,
    utc_now,
)
from yggdrasil.capabilities.retry import (
    CircuitBreaker,
    CircuitOpenError,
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


DEFAULT_CHUNK_SIZE = 64 * 1024


class StreamedResponse:
    """Streaming response envelope returned by :meth:`HTTPClient.stream_get`.

    Satisfies the ``RangeDownload`` protocol structurally (``status_code``,
    ``headers``, ``iter_chunks``, ``close``) so the media downloader can consume
    it directly without any adapter. Holds the concurrency slot for the full
    lifetime of the stream and releases it idempotently on ``close()`` /
    ``__exit__`` or when the chunk iterator is exhausted.
    """

    __slots__ = (
        "_closable",
        "_iterator",
        "_lock",
        "_release",
        "_released",
        "headers",
        "status_code",
    )

    def __init__(
        self,
        status_code: int,
        headers: dict[str, str],
        iterator: Iterator[bytes],
        closable: Any | None = None,
        release: Callable[[], None] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers
        self._iterator = iterator
        self._closable = closable
        self._release = release
        self._released = False
        self._lock = threading.Lock()

    def _release_slot(self) -> None:
        """Release the caller-owned concurrency slot at most once."""
        with self._lock:
            if self._released:
                return
            self._released = True
            release = self._release
            self._release = None
        if release is not None:
            try:
                release()
            except Exception:  # noqa: BLE001, S110 - slot release is best-effort
                pass

    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]:
        """Yield the response body in ``chunk_size`` byte slices."""
        iterator = self._iterator
        if iterator is None:
            return iter(())

        def _wrapped() -> Iterator[bytes]:
            try:
                yield from iterator
            finally:
                self._release_slot()

        return _wrapped()

    def close(self) -> None:
        """Release the underlying transport and concurrency slot (idempotent)."""
        if self._closable is not None:
            try:
                self._closable.close()
            except Exception:  # noqa: BLE001, S110 - closing a dead stream is a no-op
                pass
        self._iterator = None
        self._release_slot()

    def __enter__(self) -> StreamedResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _lazy_curl_cffi() -> Any:
    """Import ``curl_cffi`` lazily, raising a clear error when it is missing."""
    try:
        from curl_cffi import requests
    except ImportError as exc:
        raise RuntimeError(
            "curl_cffi is not installed; install the [http] extra "
            "(pip install yggdrasil[http]) to use TLS fingerprint impersonation"
        ) from exc
    return requests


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
        impersonate_transport: Any | None = None,
        proxy_mode: Literal["inherit", "direct"] = "inherit",
    ) -> None:
        if proxy_mode not in ("inherit", "direct"):
            raise ValueError(f"invalid proxy_mode {proxy_mode!r}: expected 'inherit' or 'direct'")
        self._proxy_mode: Literal["inherit", "direct"] = proxy_mode
        self._rate_limiter = RateLimiter(
            requests_per_minute, max_concurrency, clock=clock, sleeper=sleeper
        )
        self._retry_policy = RetryPolicy(
            **(retry or {}), sleeper=sleeper, clock=clock
        )
        self._breaker = CircuitBreaker(**(breaker or {}), clock=clock, sleeper=sleeper)
        self._mounts = (
            {} if proxy_mode == "direct" else proxy_mounts(http_proxy=http_proxy, https_proxy=https_proxy)
        )
        self._credentials = credentials or CredentialProvider()
        self._clock = clock or utc_now
        self._sleeper = sleeper
        self._impersonate_transport = impersonate_transport
        self._owns_client = transport is None
        self._client = self._build_client(transport)

    @property
    def proxy_mode(self) -> Literal["inherit", "direct"]:
        """Effective proxy policy: ``inherit`` (env/global) or ``direct`` (no proxy)."""
        return self._proxy_mode

    def _curl_proxy_kwargs(self) -> dict[str, Any]:
        """Proxy kwargs for ``curl_cffi`` requests honouring ``proxy_mode``.

        libcurl reads environment proxies on its own unless ``CURLOPT_PROXY``
        is explicitly set to ``""``; ``proxies={"all": ""}`` triggers exactly
        that in curl_cffi's option builder (``proxy_set=True`` with empty URL).
        """
        if self._proxy_mode == "direct":
            return {"proxies": {"http": "", "https": "", "all": ""}}
        if self._mounts:
            proxies = {
                prefix.rstrip(":/"): url for prefix, url in self._mounts.items()
            }
            return {"proxies": proxies}
        return {}

    def _build_client(self, transport: Any | None) -> Any:
        httpx = _lazy_httpx()
        trust_env = self._proxy_mode != "direct"
        if transport is not None:
            return httpx.Client(transport=transport, trust_env=trust_env)
        mounts = httpx_proxy_mounts(self._mounts)
        return httpx.Client(mounts=mounts or None, trust_env=trust_env)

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
        impersonate: str | None = None,
    ) -> HTTPResponse:
        """Issue a GET request through the full capability chain.

        When ``impersonate`` is given (e.g. ``"chrome"``) the request is routed
        through ``curl_cffi`` so the TLS/JA3 fingerprint mimics the named
        browser; see :meth:`request`.
        """
        return self.request(
            "GET", url, headers=headers, cookies=cookies, params=params, timeout=timeout,
            impersonate=impersonate,
        )

    def _merge_auth(
        self,
        headers: dict[str, str] | None,
        cookies: dict[str, str] | None,
        impersonate: str | None,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Merge credential + caller headers/cookies consistently for all paths.

        For the httpx path cookies are folded into a ``Cookie`` header; for the
        curl_cffi ``impersonate`` path the merged cookie dict is forwarded so
        session credentials are never silently dropped (H3).
        """
        merged_headers = self._credentials.auth_headers()
        if headers:
            merged_headers.update(headers)
        merged_cookies = dict(self._credentials.cookies())
        if cookies:
            merged_cookies.update(cookies)
        if merged_cookies and impersonate is None:
            merged_headers["Cookie"] = "; ".join(
                f"{k}={v}" for k, v in merged_cookies.items()
            )
        return merged_headers, merged_cookies

    def stream_get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        impersonate: str | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        timeout: float | None = 30.0,
        params: dict[str, Any] | None = None,
    ) -> StreamedResponse:
        """Stream a GET response, reusing proxy / cookies / rate-limit / breaker.

        Returns a :class:`StreamedResponse` carrying the status code, the
        sanitized response headers, and a chunked byte iterator. The body is
        never fully buffered in memory — callers pull bytes chunk by chunk,
        which is exactly what the media downloader's resumable Range loop needs.

        The concurrency slot is held for the stream's whole lifetime and
        released by :meth:`StreamedResponse.close` / ``__exit__`` (or when the
        iterator is exhausted); a connection/stream-init failure records a
        breaker failure and releases the slot immediately (M1/M2).
        """
        merged_headers, merged_cookies = self._merge_auth(headers, cookies, impersonate)
        self._breaker.before_request()
        self._rate_limiter.acquire()
        release = self._rate_limiter.release
        try:
            if impersonate is not None:
                streamed = self._stream_via_curl_cffi(
                    url,
                    merged_headers,
                    merged_cookies,
                    impersonate,
                    chunk_size,
                    timeout,
                    release=release,
                )
            else:
                streamed = self._stream_via_httpx(
                    url, merged_headers, params, chunk_size, timeout, release=release
                )
        except Exception:
            self._breaker.record_result(status=None)
            self._rate_limiter.release()
            raise
        status = streamed.status_code
        self._breaker.record_result(status=status, auth_failure=(status == 401))
        if status in (401, 403):
            streamed.close()
            raise NonRetryableError(f"HTTP {status} for {url}")
        return streamed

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
        impersonate: str | None = None,
    ) -> HTTPResponse:
        """Send a request, returning a normalized :class:`HTTPResponse`.

        Each retry attempt runs the breaker gate, acquires a fresh rate token
        plus concurrency slot, releases the slot immediately after the single
        attempt ends, and only then sleeps for backoff (M2). Transport-level
        errors (timeouts, connection failures) are retried with backoff; HTTP
        429/5xx are retried; HTTP 401/403/404 (and other non-retryable
        statuses) raise :class:`NonRetryableError`; blocking 403/429 and auth
        failures feed the circuit breaker; an open breaker raises
        :class:`CircuitOpenError` before any network call.
        """
        merged_headers, merged_cookies = self._merge_auth(headers, cookies, impersonate)
        if impersonate is not None:
            def attempt() -> HTTPResponse:
                return self._attempt_impersonated(
                    method,
                    url,
                    merged_headers,
                    merged_cookies,
                    content,
                    params,
                    timeout,
                    impersonate,
                )
        else:
            def attempt() -> HTTPResponse:
                return self._attempt(
                    method, url, merged_headers, content, params, timeout
                )

        def before_attempt() -> None:
            self._breaker.before_request()
            self._rate_limiter.acquire()

        def after_attempt() -> None:
            self._rate_limiter.release()

        return self._retry_policy.execute(
            attempt,
            retryable=self._is_retryable,
            before_attempt=before_attempt,
            after_attempt=after_attempt,
        )

    def _is_retryable(self, exc: Exception) -> bool:
        """Classify an exception for the retry policy."""
        if isinstance(exc, (NonRetryableError, CircuitOpenError)):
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

        if status in (401, 403):
            raise NonRetryableError(f"HTTP {status} for {url}")
        if status == 404:
            raise NonRetryableError(f"404 Not Found: {url}")
        if is_retryable_status(status):
            raise RetryableError(f"retryable status {status} for {url}")
        return normalized

    def _attempt_impersonated(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        cookies: dict[str, str],
        content: bytes | None,
        params: dict[str, Any] | None,
        timeout: float | None,
        impersonate: str,
    ) -> HTTPResponse:
        """Perform one curl_cffi attempt (TLS fingerprint impersonation)."""
        requests = self._impersonate_transport or _lazy_curl_cffi()
        try:
            response = requests.request(
                method,
                url,
                headers=headers,
                cookies=cookies or None,
                data=content,
                params=params,
                timeout=timeout,
                impersonate=impersonate,
                **self._curl_proxy_kwargs(),
            )
        except Exception:
            self._breaker.record_result(status=None)
            raise

        raw_headers = (
            dict(response.headers.items())
            if hasattr(response.headers, "items")
            else dict(response.headers or {})
        )
        body = response.content if isinstance(response.content, bytes) else bytes(response.content or b"")
        normalized = HTTPResponse(
            url=str(getattr(response, "url", url)),
            status_code=int(response.status_code),
            headers=sanitize_headers(raw_headers),
            content=body,
            etag=_extract_etag(raw_headers),
            content_type=_content_type(raw_headers),
        )

        status = normalized.status_code
        auth_failure = status == 401
        self._breaker.record_result(status=status, auth_failure=auth_failure)

        if status in (401, 403):
            raise NonRetryableError(f"HTTP {status} for {url}")
        if status == 404:
            raise NonRetryableError(f"404 Not Found: {url}")
        if is_retryable_status(status):
            raise RetryableError(f"retryable status {status} for {url}")
        return normalized

    def _stream_via_httpx(
        self,
        url: str,
        headers: dict[str, str],
        params: dict[str, Any] | None,
        chunk_size: int,
        timeout: float | None,
        *,
        release: Callable[[], None] | None = None,
    ) -> StreamedResponse:
        """Open a streaming httpx response and wrap it as a StreamedResponse."""
        httpx = _lazy_httpx()
        request = httpx.Request("GET", url, headers=headers, params=params)
        response = self._client.send(request, stream=True)
        status = int(response.status_code)
        resp_headers = (
            dict(response.headers.items())
            if hasattr(response.headers, "items")
            else dict(response.headers or {})
        )
        sanitized = sanitize_headers(resp_headers)

        def _chunks() -> Iterator[bytes]:
            try:
                yield from response.iter_bytes(chunk_size)
            finally:
                try:
                    response.close()
                except Exception:  # noqa: BLE001, S110 - dead stream close is a no-op
                    pass

        return StreamedResponse(status, sanitized, _chunks(), closable=response, release=release)

    def _stream_via_curl_cffi(
        self,
        url: str,
        headers: dict[str, str],
        cookies: dict[str, str],
        impersonate: str,
        chunk_size: int,
        timeout: float | None,
        *,
        release: Callable[[], None] | None = None,
    ) -> StreamedResponse:
        """Open a streaming curl_cffi response (TLS impersonation)."""
        requests = self._impersonate_transport or _lazy_curl_cffi()
        response = requests.get(
            url,
            headers=headers,
            cookies=cookies or None,
            impersonate=impersonate,
            timeout=timeout,
            stream=True,
            **self._curl_proxy_kwargs(),
        )
        status = int(response.status_code)
        raw_headers = (
            dict(response.headers.items())
            if hasattr(response.headers, "items")
            else dict(response.headers or {})
        )
        sanitized = sanitize_headers(raw_headers)

        def _chunks() -> Iterator[bytes]:
            try:
                yield from response.iter_content(chunk_size)
            finally:
                try:
                    response.close()
                except Exception:  # noqa: BLE001, S110 - dead stream close is a no-op
                    pass

        return StreamedResponse(status, sanitized, _chunks(), closable=response, release=release)
