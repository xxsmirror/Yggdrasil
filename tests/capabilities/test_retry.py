"""Offline deterministic tests for retry backoff + circuit breaker."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from tests.capabilities._helpers import FakeClock, FakeSleeper
from yggdrasil.capabilities.retry import (
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    NonRetryableError,
    RetryableError,
    RetryPolicy,
    backoff_delay,
    is_breaker_status,
    is_retryable_status,
)


def test_backoff_delay_exponential_deterministic() -> None:
    assert backoff_delay(1, base_delay=1.0) == 1.0
    assert backoff_delay(2, base_delay=1.0) == 2.0
    assert backoff_delay(3, base_delay=1.0) == 4.0
    assert backoff_delay(4, base_delay=1.0) == 8.0


def test_backoff_delay_capped_at_max() -> None:
    assert backoff_delay(10, base_delay=1.0, max_delay=30.0) == 30.0


def test_backoff_delay_jitter_zero_is_exact() -> None:
    assert backoff_delay(3, base_delay=2.0, jitter=0.0) == 8.0


def test_retry_succeeds_within_attempts() -> None:
    sleeper = FakeSleeper()
    calls = {"n": 0}

    def func() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise RetryableError("transient")
        return "ok"

    policy = RetryPolicy(max_attempts=3, base_delay=1.0, sleeper=sleeper)
    assert policy.execute(func) == "ok"
    assert calls["n"] == 3
    # slept after attempt 1 (1s) and attempt 2 (2s).
    assert sleeper.calls == [1.0, 2.0]


def test_retry_gives_up_after_max_attempts() -> None:
    sleeper = FakeSleeper()
    policy = RetryPolicy(max_attempts=3, base_delay=1.0, sleeper=sleeper)
    with pytest.raises(RetryableError):
        policy.execute(lambda: (_ for _ in ()).throw(RetryableError("nope")))
    assert len(sleeper.calls) == 2  # no sleep after final attempt


def test_retry_non_retryable_raises_immediately() -> None:
    sleeper = FakeSleeper()
    policy = RetryPolicy(max_attempts=5, base_delay=1.0, sleeper=sleeper)

    def func() -> str:
        raise NonRetryableError("404")

    with pytest.raises(NonRetryableError):
        policy.execute(func)
    assert sleeper.calls == []  # never retried


def test_retry_classifies_by_status_code() -> None:
    sleeper = FakeSleeper()

    class NotFoundExc(Exception):
        status_code = 404

    policy = RetryPolicy(max_attempts=3, sleeper=sleeper)
    with pytest.raises(NotFoundExc):
        policy.execute(lambda: (_ for _ in ()).throw(NotFoundExc()), retryable=_by_status)
    assert sleeper.calls == []


def _by_status(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status is None:
        return True
    return is_retryable_status(int(status))


def test_is_retryable_and_breaker_status() -> None:
    assert is_retryable_status(429)
    assert is_retryable_status(503)
    assert not is_retryable_status(404)
    assert is_breaker_status(403)
    assert is_breaker_status(429)
    assert not is_breaker_status(200)


def test_breaker_trips_after_consecutive_403() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=3, cooldown_seconds=30.0, clock=clock)
    assert breaker.state is CircuitState.CLOSED
    breaker.record_result(status=403)
    breaker.record_result(status=403)
    assert breaker.state is CircuitState.CLOSED  # not yet threshold
    breaker.record_result(status=403)
    assert breaker.state is CircuitState.OPEN
    with pytest.raises(CircuitOpenError):
        breaker.before_request()


def test_breaker_half_open_after_cooldown_then_closes() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=2, cooldown_seconds=10.0, clock=clock)
    breaker.record_result(status=429)
    breaker.record_result(status=429)
    assert breaker.state is CircuitState.OPEN
    clock.advance(9.0)
    assert breaker.state is CircuitState.OPEN  # still cooling
    with pytest.raises(CircuitOpenError):
        breaker.before_request()
    clock.advance(1.0)  # now cooled down
    assert breaker.state is CircuitState.HALF_OPEN
    breaker.before_request()  # probe allowed
    breaker.record_result(status=200)  # success closes
    assert breaker.state is CircuitState.CLOSED


def test_breaker_half_open_failure_reopens() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=1, cooldown_seconds=5.0, clock=clock)
    breaker.record_result(status=403)
    assert breaker.state is CircuitState.OPEN
    clock.advance(5.0)
    assert breaker.state is CircuitState.HALF_OPEN
    breaker.before_request()
    breaker.record_result(status=403)  # probe fails -> reopen
    assert breaker.state is CircuitState.OPEN


def test_breaker_half_open_blocks_second_probe() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=1, cooldown_seconds=1.0, clock=clock)
    breaker.record_result(status=403)
    clock.advance(1.0)
    assert breaker.state is CircuitState.HALF_OPEN
    breaker.before_request()  # first probe admitted
    with pytest.raises(CircuitOpenError):
        breaker.before_request()  # second probe rejected


def test_breaker_success_resets_counter() -> None:
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=3, cooldown_seconds=1.0, clock=clock)
    breaker.record_result(status=403)
    breaker.record_result(status=403)
    breaker.record_result(status=200)  # success resets
    breaker.record_result(status=403)
    breaker.record_result(status=403)
    assert breaker.state is CircuitState.CLOSED  # never reached threshold


def test_breaker_transport_failure_status_none_counts_as_failure() -> None:
    """M1: transport exceptions (status=None) are failures, not resets."""
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=2, cooldown_seconds=5.0, clock=clock)
    breaker.record_result(status=None)
    assert breaker.state is CircuitState.CLOSED
    breaker.record_result(status=None)
    assert breaker.state is CircuitState.OPEN


def test_breaker_half_open_transport_failure_reopens_and_clears_probe() -> None:
    """M1: failed HALF_OPEN probe must re-OPEN and free the probe flag."""
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=1, cooldown_seconds=5.0, clock=clock)
    breaker.record_result(status=None)
    assert breaker.state is CircuitState.OPEN
    clock.advance(5.0)
    assert breaker.state is CircuitState.HALF_OPEN
    breaker.before_request()  # probe admitted
    breaker.record_result(status=None)  # transport failure during probe
    assert breaker.state is CircuitState.OPEN
    assert breaker._half_open_probe_in_flight is False
    clock.advance(5.0)
    breaker.before_request()  # new probe allowed after cooldown
    breaker.record_result(status=200)
    assert breaker.state is CircuitState.CLOSED


def test_retry_execute_brackets_each_attempt_and_releases_before_sleep() -> None:
    events: list[str] = []
    calls = {"n": 0}

    def func() -> str:
        calls["n"] += 1
        events.append(f"attempt-{calls['n']}")
        if calls["n"] == 1:
            raise RetryableError("503")
        return "ok"

    policy = RetryPolicy(
        max_attempts=2,
        base_delay=1.0,
        sleeper=lambda seconds: events.append(f"sleep-{seconds}"),
    )
    result = policy.execute(
        func,
        before_attempt=lambda: events.append("before"),
        after_attempt=lambda: events.append("after"),
    )
    assert result == "ok"
    assert events == ["before", "attempt-1", "after", "sleep-1.0", "before", "attempt-2", "after"]


def test_retry_before_attempt_error_skips_after_attempt() -> None:
    events: list[str] = []
    policy = RetryPolicy(max_attempts=2, sleeper=lambda _s: events.append("sleep"))

    def before() -> None:
        events.append("before")
        raise CircuitOpenError("open")

    with pytest.raises(CircuitOpenError):
        policy.execute(
            lambda: events.append("func") or "ok",
            before_attempt=before,
            after_attempt=lambda: events.append("after"),
        )
    assert events == ["before"]


def test_retry_policy_default_sleeper_is_real_time_sleep() -> None:
    policy = RetryPolicy()
    assert policy._sleeper is time.sleep

    with patch("time.sleep") as mock_sleep:
        bound = RetryPolicy(base_delay=0.5, max_attempts=3)
        calls = {"n": 0}

        def flaky() -> str:
            calls["n"] += 1
            if calls["n"] < 3:
                raise RetryableError("503")
            return "ok"

        assert bound.execute(flaky) == "ok"
        assert [c.args[0] for c in mock_sleep.call_args_list] == [0.5, 1.0]


def test_retry_policy_explicit_mock_sleeper_receives_backoff_seconds() -> None:
    sleeps: list[float] = []
    policy = RetryPolicy(
        max_attempts=4, base_delay=1.5, max_delay=4.0, sleeper=sleeps.append
    )
    with pytest.raises(RetryableError):
        policy.execute(lambda: (_ for _ in ()).throw(RetryableError("boom")))
    # Delays: min(1.5,4)=1.5, min(3,4)=3.0, min(6,4)=4.0 (no sleep after last attempt).
    assert sleeps == [1.5, 3.0, 4.0]


def test_http_client_default_retry_uses_time_sleep_when_unset() -> None:
    from unittest.mock import call

    import httpx

    from yggdrasil.capabilities.http import HTTPClient

    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(503, content=b"later")
        return httpx.Response(200, content=b"ok")

    with patch("time.sleep") as mock_sleep:
        client = HTTPClient(
            transport=httpx.MockTransport(handler),
            retry={"max_attempts": 3, "base_delay": 2.0},
            breaker={"threshold": 10},
            sleeper=None,
        )
        try:
            assert client._retry_policy._sleeper is mock_sleep
            resp = client.get("https://example.test/flaky")
        finally:
            client.close()
    assert resp.status_code == 200 and state["n"] == 2
    assert mock_sleep.call_args_list == [call(2.0)]
