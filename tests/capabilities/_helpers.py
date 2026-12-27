"""Shared deterministic clock + sleeper helpers for capability tests.

These let tests drive rate limiters / retry logic with zero real delays and
fully predictable timing (per docs/rules/30-testing.md: never time.sleep()).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any


class FakeClock:
    """A controllable UTC clock advancing only when the test says so."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float | timedelta) -> None:
        if isinstance(seconds, timedelta):
            seconds = seconds.total_seconds()
        self._now = self._now + timedelta(seconds=seconds)


class FakeSleeper:
    """Records sleeps and advances the linked clock (no real waiting)."""

    def __init__(self, clock: FakeClock | None = None) -> None:
        self.clock = clock
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.clock is not None:
            self.clock.advance(seconds)


def make_offline_client(handler: Any) -> Any:
    """Build an HTTPClient wired to an httpx.MockTransport handler."""
    import httpx

    from yggdrasil.capabilities.http import HTTPClient

    return HTTPClient(
        transport=httpx.MockTransport(handler), sleeper=lambda _s: None
    )
