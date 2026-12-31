"""Exponential-backoff retry policy and a site-level circuit breaker.

Retry: distinguishes retryable errors (network timeouts, HTTP 429, HTTP 5xx)
from non-retryable ones (e.g. HTTP 404). Backoff is exponential with an
injectable sleeper and a deterministic ``jitter=0.0`` mode.

Circuit breaker: after ``threshold`` consecutive ``403`` / ``429`` or
authentication-failure responses it trips to ``open`` and fast-fails all
further requests until the cooldown elapses, then probes with a single
half-open request before closing again. Per ``docs/rules/40-security.md``
this prevents uncontrolled hammering of a target site.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import Enum
from typing import TypeVar

from yggdrasil.capabilities.rate_limit import Clock, Sleeper, utc_now

# HTTP status codes that warrant a retry.
RETRYABLE_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})
# HTTP status codes that trip the circuit breaker (blocking / auth pressure).
BREAKER_STATUS: frozenset[int] = frozenset({403, 429})

T = TypeVar("T")


class RetryableError(Exception):
    """A transient error worth retrying (network timeout, 429, 5xx)."""


class NonRetryableError(Exception):
    """A permanent error that must not be retried (e.g. HTTP 404)."""


def is_retryable_status(status: int) -> bool:
    """True when an HTTP status should be retried."""
    return status in RETRYABLE_STATUS


def is_breaker_status(status: int) -> bool:
    """True when an HTTP status contributes to circuit-breaker trips."""
    return status in BREAKER_STATUS


def backoff_delay(
    attempt: int,
    *,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    jitter: float = 0.0,
) -> float:
    """Exponential backoff for a 1-based ``attempt``: ``base * 2**(attempt-1)``.

    Capped at ``max_delay``. With ``jitter=0.0`` the result is exact and
    deterministic so tests can hand-verify the cadence.
    """
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    delay = base_delay * (2 ** (attempt - 1))
    delay = min(delay, max_delay)
    if jitter > 0:
        delay = delay * (1.0 + jitter)
    return delay


class RetryPolicy:
    """Retries a callable with exponential backoff until it succeeds or gives up.

    By default backoff waits use the real ``time.sleep``; offline tests MUST
    inject an explicit no-op or fake ``sleeper`` to stay fast and deterministic.
    """

    def __init__(
        self,
        *,
        max_attempts: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 60.0,
        jitter: float = 0.0,
        sleeper: Sleeper | None = None,
        clock: Clock | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if base_delay < 0 or max_delay < 0:
            raise ValueError("delays must be >= 0")
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._jitter = jitter
        self._sleeper: Sleeper = time.sleep if sleeper is None else sleeper
        self._clock: Clock = clock or utc_now

    def execute(
        self,
        func: Callable[[], T],
        *,
        retryable: Callable[[Exception], bool] | None = None,
        before_attempt: Callable[[], None] | None = None,
        after_attempt: Callable[[], None] | None = None,
    ) -> T:
        """Run ``func``, retrying retryable failures up to ``max_attempts``.

        ``retryable`` classifies an exception; default treats
        :class:`NonRetryableError` as fatal and everything else as retryable.
        ``before_attempt`` / ``after_attempt`` bracket each single attempt (used
        by the HTTP client to acquire a fresh rate token + concurrency slot per
        attempt and release the slot *before* any backoff sleep). Returns the
        first successful result or re-raises the last error.
        """
        last_exc: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            if before_attempt is not None:
                before_attempt()
            delay: float | None = None
            try:
                return func()
            except NonRetryableError:
                raise
            except Exception as exc:
                last_exc = exc
                if retryable is not None and not retryable(exc):
                    raise
                if attempt >= self._max_attempts:
                    break
                delay = backoff_delay(
                    attempt,
                    base_delay=self._base_delay,
                    max_delay=self._max_delay,
                    jitter=self._jitter,
                )
            finally:
                if after_attempt is not None:
                    after_attempt()
            assert delay is not None
            self._sleeper(delay)
        assert last_exc is not None
        raise last_exc


class CircuitState(str, Enum):
    """Circuit-breaker state machine."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(Exception):
    """Raised when a request is rejected because the breaker is open."""


class CircuitBreaker:
    """Trip after ``threshold`` consecutive blocking/auth failures, then cool down.

    All state reads and transitions are serialized by a re-entrant lock, so a
    breaker instance shared across worker threads admits at most one half-open
    probe and never loses failure counts to a race.
    """

    def __init__(
        self,
        *,
        threshold: int = 5,
        cooldown_seconds: float = 30.0,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
    ) -> None:
        if threshold < 1:
            raise ValueError("threshold must be >= 1")
        self._threshold = threshold
        self._cooldown = timedelta(seconds=cooldown_seconds)
        self._clock: Clock = clock or utc_now
        self._sleeper: Sleeper = sleeper or (lambda _s: None)
        self._lock = threading.RLock()
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._opened_at: datetime | None = None
        self._half_open_probe_in_flight = False

    @property
    def state(self) -> CircuitState:
        """Current breaker state (recomputed lazily when OPEN cools down)."""
        with self._lock:
            if self._state is CircuitState.OPEN and self._cooled_down():
                self._state = CircuitState.HALF_OPEN
                self._half_open_probe_in_flight = False
            return self._state

    def _cooled_down(self) -> bool:
        assert self._opened_at is not None
        return (self._clock() - self._opened_at) >= self._cooldown

    def before_request(self) -> None:
        """Gate a request: fast-fail when OPEN, allow one probe when HALF_OPEN."""
        with self._lock:
            current = self.state
            if current is CircuitState.OPEN:
                raise CircuitOpenError("circuit is open: rejecting request to protect target")
            if current is CircuitState.HALF_OPEN:
                if self._half_open_probe_in_flight:
                    raise CircuitOpenError("circuit is half-open: probe already in flight")
                self._half_open_probe_in_flight = True

    def record_result(
        self,
        *,
        status: int | None,
        auth_failure: bool = False,
        failure: bool = False,
    ) -> None:
        """Fold a response outcome into the breaker (reset or trip).

        Transport failures (``status=None``), explicit ``failure=True`` marks,
        blocking statuses (403/429) and auth failures (401) all count as
        failures. In ``HALF_OPEN`` any such failure re-opens the breaker (and
        clears the in-flight probe flag); a genuine success resets to CLOSED.
        """
        failed = (
            failure
            or status is None
            or (status is not None and is_breaker_status(status))
            or auth_failure
        )
        with self._lock:
            if failed:
                self._consecutive_failures += 1
                if (
                    self._state is CircuitState.HALF_OPEN
                    or self._consecutive_failures >= self._threshold
                ):
                    self._trip()
            else:
                # A successful probe closes the breaker; any success resets counters.
                self._reset()

    def _trip(self) -> None:
        self._state = CircuitState.OPEN
        self._opened_at = self._clock()
        self._consecutive_failures = 0
        self._half_open_probe_in_flight = False

    def _reset(self) -> None:
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._opened_at = None
        self._half_open_probe_in_flight = False

