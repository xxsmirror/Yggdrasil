"""Rate limiting and concurrency control.

A site-isolated rate limiter built from ``manifest.yaml``'s
``rate_limit`` block (``requests_per_minute`` + ``max_concurrency``).

Both the clock and the sleeper are injectable so unit tests run with zero
real delays (deterministic), per ``docs/rules/20-coding-standards.md`` and
``docs/rules/30-testing.md``. Tests MUST NOT call real ``time.sleep()``.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Protocol

# One minute, expressed in seconds, used to convert requests_per_minute into
# a per-second refill rate.
_SECONDS_PER_MINUTE = 60.0


class Clock(Protocol):
    """Anything returning the current UTC datetime."""

    def __call__(self) -> datetime: ...  # pragma: no cover - protocol stub


class Sleeper(Protocol):
    """Anything that blocks for ``seconds`` (tests inject a no-op)."""

    def __call__(self, seconds: float) -> None: ...  # pragma: no cover - protocol stub


def utc_now() -> datetime:
    """Default clock: current UTC time (never naive local time)."""
    return datetime.now(UTC)


def real_sleep(seconds: float) -> None:
    """Default sleeper: real blocking delay (never used in unit tests)."""
    import time

    time.sleep(seconds)


class TokenBucketRateLimiter:
    """Token-bucket rate limiter refilled continuously from ``requests_per_minute``.

    Each call to :meth:`acquire` consumes one token. When the bucket is empty
    the limiter sleeps just long enough for the required tokens to refill,
    then proceeds — so callers observe a precise, deterministic cadence when
    driven by an injected clock + sleeper. All state transitions are guarded
    by a :class:`threading.Lock`, making the limiter safe to share across
    worker threads.
    """

    def __init__(
        self,
        requests_per_minute: int,
        *,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
    ) -> None:
        if requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be > 0")
        self._rate = requests_per_minute / _SECONDS_PER_MINUTE
        self._capacity = float(requests_per_minute)
        self._tokens = float(requests_per_minute)
        self._last = (clock or utc_now)()
        self._clock: Clock = clock or utc_now
        self._sleeper: Sleeper = sleeper or real_sleep
        self._lock = threading.Lock()

    def _refill(self, now: datetime) -> None:
        """Add tokens accrued since the last refill (never beyond capacity)."""
        elapsed = (now - self._last).total_seconds()
        if elapsed <= 0:
            return
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
        self._last = now

    def acquire(self, *, tokens: float = 1.0) -> datetime:
        """Block until ``tokens`` can be consumed; return the grant time.

        Sleeps only the precise deficit duration via the injected sleeper, so
        deterministic tests observe exact timing without real delays. The
        refill + check-and-consume step is re-verified under the lock after
        waking, so concurrent threads can never overdraw the bucket.
        """
        if tokens <= 0:
            raise ValueError("tokens must be > 0")
        while True:
            with self._lock:
                now = self._clock()
                self._refill(now)
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return now
                deficit = tokens - self._tokens
                wait = deficit / self._rate
            # Sleep outside the lock so concurrent waiters queue naturally.
            self._sleeper(wait)


class ConcurrencyLimiter:
    """Counting-semaphore bounding the number of in-flight operations.

    Used to honour ``manifest.yaml``'s ``max_concurrency``. Acquiring blocks
    on a :class:`threading.Condition` only when more than ``max`` callers are
    already inside the critical section, so it is safe to share across threads.
    """

    def __init__(
        self,
        max_concurrency: int,
        *,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
    ) -> None:
        if max_concurrency <= 0:
            raise ValueError("max_concurrency must be > 0")
        self._max = max_concurrency
        self._active = 0
        self._clock: Clock = clock or utc_now
        self._sleeper: Sleeper = sleeper or real_sleep
        self._cond = threading.Condition()

    def acquire(self) -> datetime:
        """Block until a concurrency slot is free; return the grant time."""
        with self._cond:
            while self._active >= self._max:
                self._cond.wait()
            self._active += 1
            return self._clock()

    def release(self) -> None:
        """Return a previously acquired slot to the pool."""
        with self._cond:
            if self._active <= 0:
                raise RuntimeError("release() called without a matching acquire()")
            self._active -= 1
            self._cond.notify_all()


class RateLimiter:
    """Composite per-site limiter combining token-bucket + concurrency.

    A single facade the HTTP client can acquire one unit of (rate + slot)
    from before issuing a request and release afterwards.
    """

    def __init__(
        self,
        requests_per_minute: int,
        max_concurrency: int,
        *,
        clock: Clock | None = None,
        sleeper: Sleeper | None = None,
    ) -> None:
        self.bucket = TokenBucketRateLimiter(
            requests_per_minute, clock=clock, sleeper=sleeper
        )
        self.concurrency = ConcurrencyLimiter(max_concurrency, clock=clock, sleeper=sleeper)

    def acquire(self) -> datetime:
        """Acquire rate budget then a concurrency slot."""
        self.bucket.acquire()
        return self.concurrency.acquire()

    def release(self) -> None:
        """Release the concurrency slot (rate budget is spent per call)."""
        self.concurrency.release()


def cooldown(seconds: float, *, jitter: float = 0.0) -> timedelta:
    """Compute a deterministic cooldown timedelta (jitter=0.0 is exact)."""
    if seconds < 0:
        raise ValueError("cooldown seconds must be >= 0")
    return timedelta(seconds=seconds + (0.0 if jitter <= 0 else seconds * jitter))
