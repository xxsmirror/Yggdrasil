"""Offline deterministic tests for the token-bucket rate limiter."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tests.capabilities._helpers import FakeClock, FakeSleeper
from yggdrasil.capabilities.rate_limit import (
    ConcurrencyLimiter,
    RateLimiter,
    TokenBucketRateLimiter,
)


def test_token_bucket_allows_burst_within_capacity() -> None:
    clock = FakeClock()
    sleeper = FakeSleeper(clock)
    rl = TokenBucketRateLimiter(60, clock=clock, sleeper=sleeper)
    # capacity == 60 requests; first 60 grants are immediate.
    for _ in range(60):
        rl.acquire()
    assert sleeper.calls == []  # never had to wait


def test_token_bucket_waits_when_empty_then_refills() -> None:
    clock = FakeClock()
    sleeper = FakeSleeper(clock)
    rl = TokenBucketRateLimiter(60, clock=clock, sleeper=sleeper)  # 1 token/sec
    for _ in range(60):
        rl.acquire()
    # 61st request must wait ~1s for one token to refill.
    rl.acquire()
    assert len(sleeper.calls) == 1
    assert sleeper.calls[0] == pytest.approx(1.0, rel=1e-6)


def test_token_bucket_partial_wait_for_two_tokens() -> None:
    clock = FakeClock()
    sleeper = FakeSleeper(clock)
    rl = TokenBucketRateLimiter(60, clock=clock, sleeper=sleeper)
    for _ in range(60):
        rl.acquire()
    rl.acquire(tokens=2.0)  # need 2 tokens, 0 available -> wait 2s
    assert sleeper.calls[0] == pytest.approx(2.0, rel=1e-6)


def test_token_bucket_refill_accrues_over_elapsed_time() -> None:
    clock = FakeClock()
    rl = TokenBucketRateLimiter(120, clock=clock, sleeper=FakeSleeper(clock))  # 2/sec
    assert rl._tokens == pytest.approx(120.0)
    rl.acquire()  # -> 119 tokens, _last = T0
    clock.advance(timedelta(seconds=5))  # 5s elapsed -> +10 tokens, capped at 120
    rl.acquire()  # refills to 120, consumes 1 -> 119
    assert rl._tokens == pytest.approx(119.0, abs=1e-6)


def test_token_bucket_refill_capped_at_capacity() -> None:
    clock = FakeClock()
    rl = TokenBucketRateLimiter(10, clock=clock, sleeper=FakeSleeper(clock))  # capacity 10
    rl.acquire()  # 9 tokens left
    clock.advance(timedelta(seconds=100))  # would accrue far more than capacity
    rl.acquire()  # refills but capped at 10, consumes 1 -> 9
    assert rl._tokens == pytest.approx(9.0, abs=1e-6)


def test_concurrency_limiter_bounds_inflight() -> None:
    clock = FakeClock()
    cl = ConcurrencyLimiter(2, clock=clock)
    cl.acquire()
    cl.acquire()
    # Two slots consumed; a third acquire would block on a real condvar.
    assert cl._active == 2
    cl.release()
    assert cl._active == 1


def test_rate_limiter_composes_bucket_and_concurrency() -> None:
    clock = FakeClock()
    sleeper = FakeSleeper(clock)
    rl = RateLimiter(60, 2, clock=clock, sleeper=sleeper)
    t1 = rl.acquire()
    t2 = rl.acquire()
    assert t1 <= t2
    assert rl.concurrency._active == 2
    rl.release()
    assert rl.concurrency._active == 1


def test_invalid_config_rejected() -> None:
    with pytest.raises(ValueError):
        TokenBucketRateLimiter(0)
    with pytest.raises(ValueError):
        ConcurrencyLimiter(0)
