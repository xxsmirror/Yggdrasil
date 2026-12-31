"""Offline tests for Slice 7: worker thread pool + shared per-site limits.

All tests use ``tmp_path``, ``httpx.MockTransport`` and threading
synchronization primitives (``Barrier`` / ``Event`` / ``Lock``). Zero real
network, zero external services, deterministic UTC timestamps.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from tests.capabilities._helpers import FakeClock
from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.capabilities.rate_limit import ConcurrencyLimiter, RateLimiter
from yggdrasil.capabilities.retry import CircuitBreaker, CircuitOpenError, CircuitState
from yggdrasil.contracts.plugin import RateLimit
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.cli import app
from yggdrasil.runtime.plugin_loader import SiteLimiterRegistry
from yggdrasil.runtime.runner import PoolStats, run_worker_pool
from yggdrasil.storage.task_store import TaskStore

_CONNECTOR = (
    "from yggdrasil.contracts.plugin import PluginResult\n"
    "\n"
    "def run(task, ctx):\n"
    "    ctx.http.get(task.target_url)\n"
    "    return PluginResult()\n"
)
_OFFLINE_CONNECTOR = (
    "from yggdrasil.contracts.plugin import PluginResult\n"
    "\n"
    "def run(task, ctx):\n"
    "    return PluginResult()\n"
)


def _write_site(
    sites_dir: Path,
    site_id: str,
    *,
    requests_per_minute: int = 6000,
    max_concurrency: int = 1,
    connector: str = _CONNECTOR,
) -> Path:
    base = sites_dir / site_id
    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.yaml").write_text(
        "\n".join(
            [
                f"site_id: {site_id}",
                f"name: {site_id}",
                'version: "1.0"',
                "mode: full",
                "workers: [watch]",
                "capabilities: [http, rate_limit, retry]",
                "external_bins: []",
                "rate_limit:",
                f"  requests_per_minute: {requests_per_minute}",
                f"  max_concurrency: {max_concurrency}",
                "default_sinks: [json]",
                "export:",
                "  entry_worker: watch",
                "  entry_action: poll",
                "  default_sink: json",
                "  extra_assets: []",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (base / "connector.py").write_text(connector, encoding="utf-8")
    return base


def _enqueue_task(
    store: TaskStore,
    *,
    site_id: str,
    url: str,
    now: datetime,
    task_id: str | None = None,
    use_id_in_url: bool = False,
) -> str:
    tid = task_id or uuid.uuid4().hex
    task = Task(
        task_id=tid,
        site_id=site_id,
        worker_type="watch",
        action="poll",
        target_url=f"{url.rstrip('/')}/{tid}" if use_id_in_url else url,
        params={},
        idempotency_key=f"test:{site_id}:{tid}",
        priority=50,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )
    store.enqueue(task, now=now)
    return tid


def _client_factory(handler: Any) -> Any:
    """Return a factory building a private MockTransport HTTPClient per thread."""

    def _make(_index: int) -> HTTPClient:
        return HTTPClient(transport=httpx.MockTransport(handler))

    return _make


def _ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="ok")


# --------------------------------------------------------------------------
# Thread-safety of capabilities + SiteLimiterRegistry
# --------------------------------------------------------------------------


def test_site_limiter_registry_caches_one_instance_per_site() -> None:
    """Different sites get distinct limiters; repeated lookups share identity."""
    registry = SiteLimiterRegistry()
    rate_a = RateLimit(requests_per_minute=120, max_concurrency=1)
    rate_b = RateLimit(requests_per_minute=600, max_concurrency=3)

    a1 = registry.get("site_a", rate_a)
    a2 = registry.get("site_a", rate_a)
    b1 = registry.get("site_b", rate_b)

    assert a1 is a2
    assert a1.rate_limiter is a2.rate_limiter
    assert a1.breaker is a2.breaker
    assert a1.rate_limiter is not b1.rate_limiter
    assert a1.breaker is not b1.breaker
    assert set(registry.site_ids()) == {"site_a", "site_b"}


def test_site_limiter_registry_concurrent_creation_is_single_instance() -> None:
    """Racing lookups for the same site_id return the exact same object."""
    registry = SiteLimiterRegistry()
    rate = RateLimit(requests_per_minute=60, max_concurrency=2)
    barrier = threading.Barrier(8)
    results: list[Any] = []

    def _lookup() -> None:
        barrier.wait()
        results.append(registry.get("raced_site", rate))

    threads = [threading.Thread(target=_lookup) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(results) == 8
    assert all(entry is results[0] for entry in results)


class _LockedSleeper:
    """Thread-safe fake sleeper advancing a shared FakeClock deterministically."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        with self._lock:
            self.calls.append(seconds)
            self._clock.advance(seconds)


def test_token_bucket_thread_safe_never_overdraws() -> None:
    """Concurrent acquisitions re-check balance under lock after sleeping."""
    clock = FakeClock()
    sleeper = _LockedSleeper(clock)
    rl = RateLimiter(60, 4, clock=clock, sleeper=sleeper)
    barrier = threading.Barrier(12)
    errors: list[BaseException] = []

    def _acquire_ten() -> None:
        try:
            barrier.wait()
            for _ in range(10):
                rl.acquire()
                rl.release()
        except BaseException as exc:  # noqa: BLE001 - surface thread failures
            errors.append(exc)

    threads = [threading.Thread(target=_acquire_ten) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert errors == []
    assert rl.bucket._tokens >= -1e-9
    assert rl.concurrency._active == 0


def test_concurrency_limiter_bounds_inflight_across_threads() -> None:
    """Only ``max`` threads may hold concurrency slots at the same instant."""
    limiter = ConcurrencyLimiter(2)
    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    active = 0
    max_active = 0
    errors: list[BaseException] = []

    def _enter() -> None:
        nonlocal active, max_active
        try:
            limiter.acquire()
            try:
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                barrier.wait()  # breaks if a 3rd thread enters the slot
                with lock:
                    active -= 1
            finally:
                limiter.release()
        except BaseException as exc:  # noqa: BLE001 - surface thread failures
            errors.append(exc)

    threads = [threading.Thread(target=_enter) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert errors == []
    assert max_active == 2
    assert limiter._active == 0


def test_circuit_breaker_thread_safe_single_half_open_probe() -> None:
    """Under racing callers, only one half-open probe is ever admitted."""
    breaker = CircuitBreaker(threshold=1, cooldown_seconds=0.0, clock=FakeClock())
    breaker.record_result(status=403)
    assert breaker.state is CircuitState.HALF_OPEN

    barrier = threading.Barrier(8)
    admitted: list[bool] = []

    def _gate() -> None:
        barrier.wait()
        try:
            breaker.before_request()
            admitted.append(True)
        except CircuitOpenError:
            admitted.append(False)

    threads = [threading.Thread(target=_gate) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert admitted.count(True) == 1
    assert admitted.count(False) == 7


# --------------------------------------------------------------------------
# Pool execution: cross-site parallel, same-site protection, quota, CLI
# --------------------------------------------------------------------------


def test_cross_site_tasks_run_in_parallel(tmp_path: Path) -> None:
    """Barrier proves two sites execute simultaneously, not serially."""
    sites = tmp_path / "sites"
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    _write_site(sites, "site_a", max_concurrency=1)
    _write_site(sites, "site_b", max_concurrency=1)
    barrier = threading.Barrier(2, timeout=5)

    def handler(request: httpx.Request) -> httpx.Response:
        barrier.wait()  # raises BrokenBarrierError if only one thread enters
        return httpx.Response(200, text=str(request.url))

    now = datetime.now(UTC)
    store = TaskStore(data / "tasks.db")
    _enqueue_task(store, site_id="site_a", url="https://site_a.test/1", now=now)
    _enqueue_task(store, site_id="site_b", url="https://site_b.test/1", now=now)
    store.close()

    registry = SiteLimiterRegistry()
    stats = run_worker_pool(
        "watch",
        data,
        sites,
        concurrency=2,
        http_client_factory=_client_factory(handler),
        limiter_registry=registry,
        now=now,
    )
    assert stats == PoolStats(processed=2, succeeded=2, failed=0)
    assert set(registry.site_ids()) == {"site_a", "site_b"}


def test_same_site_max_concurrency_one_protects_target(tmp_path: Path) -> None:
    """4 threads on 4 tasks of a max_concurrency=1 site never overlap requests."""
    sites = tmp_path / "sites"
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    _write_site(sites, "slow_site", requests_per_minute=6000, max_concurrency=1)

    lock = threading.Lock()
    active = 0
    max_active = 0
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            seen_urls.append(str(request.url))
        time.sleep(0.02)  # simulate transfer latency so overlap would be observable
        with lock:
            active -= 1
        return httpx.Response(200, text="ok")

    now = datetime.now(UTC)
    store = TaskStore(data / "tasks.db")
    for i in range(4):
        _enqueue_task(store, site_id="slow_site", url=f"https://slow.test/{i}", now=now)
    store.close()

    registry = SiteLimiterRegistry()
    stats = run_worker_pool(
        "watch",
        data,
        sites,
        concurrency=4,
        http_client_factory=_client_factory(handler),
        limiter_registry=registry,
        now=now,
    )
    assert stats == PoolStats(processed=4, succeeded=4, failed=0)
    assert max_active == 1
    assert len(set(seen_urls)) == 4  # every distinct task fetched exactly once
    assert registry.site_ids() == ["slow_site"]
    assert (
        registry.get("slow_site", RateLimit(requests_per_minute=6000, max_concurrency=1))
        .rate_limiter.concurrency._active
        == 0
    )

    store = TaskStore(data / "tasks.db")
    succeeded = store.list_tasks(status="succeeded", limit=100)
    assert len(succeeded) == 4
    assert all(t.attempt == 1 for t in succeeded)
    store.close()


def test_shared_circuit_breaker_state_across_threads(tmp_path: Path) -> None:
    """Blocking failures from one thread trip the breaker for all threads."""
    sites = tmp_path / "sites"
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    _write_site(sites, "breaker_site", max_concurrency=4)
    hits = 0
    hits_lock = threading.Lock()

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        with hits_lock:
            hits += 1
        return httpx.Response(403, text="blocked")

    now = datetime.now(UTC)
    store = TaskStore(data / "tasks.db")
    for i in range(2):
        _enqueue_task(store, site_id="breaker_site", url=f"https://blocked.test/{i}", now=now)
    store.close()

    registry = SiteLimiterRegistry(breaker={"threshold": 2, "cooldown_seconds": 3600.0})
    first = run_worker_pool(
        "watch",
        data,
        sites,
        concurrency=2,
        http_client_factory=_client_factory(handler),
        limiter_registry=registry,
        now=now,
    )
    # M3: 403 is no longer a successful fetch -> both tasks fail non-retryably.
    assert first == PoolStats(processed=2, succeeded=0, failed=2)
    assert hits == 2
    assert (
        registry.get("breaker_site", RateLimit(requests_per_minute=6000, max_concurrency=4))
        .breaker.state
        is CircuitState.OPEN
    )

    store = TaskStore(data / "tasks.db")
    _enqueue_task(store, site_id="breaker_site", url="https://blocked.test/2", now=now)
    store.close()

    second = run_worker_pool(
        "watch",
        data,
        sites,
        concurrency=2,
        http_client_factory=_client_factory(handler),
        limiter_registry=registry,
        now=now,
    )
    assert second == PoolStats(processed=1, succeeded=0, failed=1)
    assert hits == 2  # circuit-open fast-fail never touched the transport


def test_max_tasks_quota_and_unique_lease_owners(tmp_path: Path) -> None:
    """Multi-thread max_tasks is exact; every thread owns a distinct lease_owner."""
    sites = tmp_path / "sites"
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    _write_site(sites, "quota_a", max_concurrency=4)
    _write_site(sites, "quota_b", max_concurrency=4)
    barrier = threading.Barrier(4, timeout=5)
    lock = threading.Lock()
    owners: set[str] = set()
    requests_seen = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests_seen
        with lock:
            requests_seen += 1
            index = requests_seen
        if index <= 4:
            barrier.wait()  # all 4 threads are active simultaneously
        task_id = str(request.url).rsplit("/", 1)[-1]
        store = TaskStore(data / "tasks.db")
        try:
            task = store.get_task(task_id)
            assert task is not None
            with lock:
                owners.add(task.lease_owner or "")
        finally:
            store.close()
        return httpx.Response(200, text="ok")

    now = datetime.now(UTC)
    store = TaskStore(data / "tasks.db")
    for i in range(12):
        _enqueue_task(
            store,
            site_id="quota_a" if i % 2 == 0 else "quota_b",
            url="https://quota.test",
            now=now,
            use_id_in_url=True,
        )
    store.close()

    stats = run_worker_pool(
        "watch",
        data,
        sites,
        concurrency=4,
        max_tasks=5,
        http_client_factory=_client_factory(handler),
        now=now,
    )
    assert stats == PoolStats(processed=5, succeeded=5, failed=0)
    assert len(owners) == 4
    assert all(re.fullmatch(r"watch-pid\d+-t[0-3]", owner) for owner in owners)

    store = TaskStore(data / "tasks.db")
    assert store.count_by_status("succeeded") == 5
    assert store.count_by_status("pending") == 7
    tasks = store.list_tasks(limit=100)
    assert all(t.attempt == 1 for t in tasks if t.status == "succeeded")
    assert all(t.attempt == 0 for t in tasks if t.status == "pending")
    store.close()


def test_cli_run_watch_with_concurrency_two(tmp_path: Path) -> None:
    """``ygg run --worker watch -c 2`` executes all queued tasks end-to-end."""
    sites = tmp_path / "sites"
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    _write_site(sites, "cli_site", connector=_OFFLINE_CONNECTOR)
    runner = CliRunner()

    for i in range(4):
        result = runner.invoke(
            app,
            [
                "--data-dir", str(data), "--sites-dir", str(sites),
                "enqueue", "cli_site", "--worker", "watch", "--action", "poll",
                "--url", f"https://cli.test/{i}", "--key", f"cli-{i}",
            ],
        )
        assert result.exit_code == 0, result.output

    run_result = runner.invoke(
        app,
        [
            "--data-dir", str(data), "--sites-dir", str(sites),
            "run", "--worker", "watch", "-c", "2",
        ],
    )
    assert run_result.exit_code == 0, run_result.output
    assert "worker=watch processed=4" in run_result.output
    assert "succeeded=4 failed=0" in run_result.output

    status = runner.invoke(
        app, ["--data-dir", str(data), "--sites-dir", str(sites), "status"]
    )
    assert status.exit_code == 0, status.output
    assert "succeeded: 4" in status.output


@pytest.mark.parametrize("bad_concurrency", ["0", "-2"])
def test_cli_rejects_invalid_concurrency(
    tmp_path: Path, bad_concurrency: str
) -> None:
    """``--concurrency`` / ``-c`` must be >= 1."""
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "--data-dir", str(tmp_path / "data"),
            "run", "--worker", "watch", "-c", bad_concurrency,
        ],
    )
    assert result.exit_code != 0


def test_stop_event_gracefully_drains_inflight_tasks(tmp_path: Path) -> None:
    """Setting stop_event stops new claims while in-flight tasks finish."""
    sites = tmp_path / "sites"
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    _write_site(sites, "stop_site", max_concurrency=4)
    both_inflight = threading.Event()
    release = threading.Event()
    handler_hits = 0
    hits_lock = threading.Lock()

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal handler_hits
        with hits_lock:
            handler_hits += 1
            if handler_hits == 2:
                both_inflight.set()
        release.wait(timeout=5)
        return httpx.Response(200, text="ok")

    now = datetime.now(UTC)
    store = TaskStore(data / "tasks.db")
    for i in range(6):
        _enqueue_task(store, site_id="stop_site", url=f"https://stop.test/{i}", now=now)
    store.close()

    stop_event = threading.Event()
    result: list[PoolStats] = []

    def _run() -> None:
        result.append(
            run_worker_pool(
                "watch",
                data,
                sites,
                concurrency=2,
                stop_event=stop_event,
                http_client_factory=_client_factory(handler),
                now=now,
            )
        )

    runner_thread = threading.Thread(target=_run)
    runner_thread.start()
    assert both_inflight.wait(timeout=5)
    stop_event.set()
    release.set()
    runner_thread.join(timeout=5)
    assert not runner_thread.is_alive()

    assert result == [PoolStats(processed=2, succeeded=2, failed=0)]
    assert handler_hits == 2
    store = TaskStore(data / "tasks.db")
    assert store.count_by_status("succeeded") == 2
    assert store.count_by_status("pending") == 4
    assert store.count_by_status("leased") == 0
    store.close()


def test_single_thread_path_matches_legacy_behavior(tmp_path: Path) -> None:
    """``concurrency=1`` processes tasks sequentially with legacy stats."""
    sites = tmp_path / "sites"
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    _write_site(sites, "single_site")
    now = datetime.now(UTC)
    store = TaskStore(data / "tasks.db")
    for i in range(3):
        _enqueue_task(store, site_id="single_site", url=f"https://single.test/{i}", now=now)
    store.close()

    stats = run_worker_pool(
        "watch", data, sites, concurrency=1, http_client_factory=_client_factory(_ok), now=now
    )
    assert stats == PoolStats(processed=3, succeeded=3, failed=0)
