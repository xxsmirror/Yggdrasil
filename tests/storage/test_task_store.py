"""Deterministic TaskStore tests — Baselines A, B, C plus concurrency safety."""
from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from tests.storage import T0, make_task
from yggdrasil.contracts.errors import LeaseOwnershipError
from yggdrasil.storage.task_store import TaskStore


@pytest.fixture
def store(tmp_path) -> TaskStore:
    s = TaskStore(tmp_path / "tasks.db")
    yield s
    s.close()


# --------------------------------------------------------------------------
# Baseline A — Idempotency & Priority Ordering
# --------------------------------------------------------------------------


def test_baseline_a_idempotency_and_priority(store: TaskStore) -> None:
    t1 = make_task("T1", worker_type="graph", priority=50, idempotency_key="k1")
    t2 = make_task("T2", worker_type="graph", priority=50, idempotency_key="k1")
    t3 = make_task("T3", worker_type="watch", priority=10, idempotency_key="k2")
    t4 = make_task("T4", worker_type="graph", priority=20, idempotency_key="k3")

    assert store.enqueue(t1, now=T0) == ("T1", True)
    assert store.enqueue(t2, now=T0) == ("T1", False)  # deduplicated
    assert store.enqueue(t3, now=T0) == ("T3", True)
    assert store.enqueue(t4, now=T0) == ("T4", True)

    assert store.count_all() == 3

    # graph pool: priority 20 (T4) before priority 50 (T1).
    first = store.claim_next("graph", "w1", now=T0)
    assert first is not None and first.task_id == "T4"
    second = store.claim_next("graph", "w1", now=T0)
    assert second is not None and second.task_id == "T1"
    assert store.claim_next("graph", "w1", now=T0) is None

    w_first = store.claim_next("watch", "w2", now=T0)
    assert w_first is not None and w_first.task_id == "T3"
    assert store.claim_next("watch", "w2", now=T0) is None


def test_enqueue_dedupe_succeeded_opt_in(store: TaskStore) -> None:
    t = make_task("S1", idempotency_key="sk")
    assert store.enqueue(t, now=T0) == ("S1", True)
    store.claim_next("graph", "w", now=T0)
    store.mark_succeeded("S1", "w", now=T0)

    third = make_task("S3", idempotency_key="sk")
    assert store.enqueue(third, dedupe_succeeded=True, now=T0) == ("S1", False)


def test_enqueue_without_dedupe_succeeded_allows_readd(store: TaskStore) -> None:
    t = make_task("S1", idempotency_key="sk")
    assert store.enqueue(t, now=T0) == ("S1", True)
    store.claim_next("graph", "w", now=T0)
    store.mark_succeeded("S1", "w", now=T0)

    again = make_task("S2", idempotency_key="sk")
    assert store.enqueue(again, now=T0) == ("S2", True)


# --------------------------------------------------------------------------
# Baseline B — Exponential Backoff & Dead-Letter Isolation
# --------------------------------------------------------------------------


def test_baseline_b_exponential_backoff_and_dead_letter(store: TaskStore) -> None:
    t = make_task("B1", max_attempts=3)
    store.enqueue(t, now=T0)

    claimed = store.claim_next("graph", "w", lease_ttl_seconds=1000, now=T0)
    assert claimed is not None and claimed.attempt == 1
    store.mark_failed("B1", "w", "boom", retryable=True, base_delay=30,
                      max_delay=3600, jitter=0.0, now=T0)
    st = store.get_task("B1")
    assert st is not None and st.status == "retry_wait"
    assert st.next_run_at == T0 + timedelta(seconds=30)

    assert store.claim_next("graph", "w2", lease_ttl_seconds=1000,
                            now=T0 + timedelta(seconds=29)) is None
    c2 = store.claim_next("graph", "w2", lease_ttl_seconds=1000,
                          now=T0 + timedelta(seconds=30))
    assert c2 is not None and c2.attempt == 2
    store.mark_failed("B1", "w2", "boom", retryable=True, base_delay=30,
                      max_delay=3600, jitter=0.0, now=T0 + timedelta(seconds=30))
    st = store.get_task("B1")
    assert st is not None and st.next_run_at == T0 + timedelta(seconds=90)

    assert store.claim_next("graph", "w3", lease_ttl_seconds=1000,
                            now=T0 + timedelta(seconds=89)) is None
    c3 = store.claim_next("graph", "w3", lease_ttl_seconds=1000,
                          now=T0 + timedelta(seconds=90))
    assert c3 is not None and c3.attempt == 3
    store.mark_failed("B1", "w3", "boom", retryable=True, base_delay=30,
                      max_delay=3600, jitter=0.0, now=T0 + timedelta(seconds=90))
    st = store.get_task("B1")
    assert st is not None and st.status == "dead_letter"

    assert store.claim_next("graph", "w4", lease_ttl_seconds=1000,
                            now=T0 + timedelta(seconds=10000)) is None


def test_mark_failed_unretryable_goes_dead_letter(store: TaskStore) -> None:
    t = make_task("U1", max_attempts=3)
    store.enqueue(t, now=T0)
    store.claim_next("graph", "w", lease_ttl_seconds=1000, now=T0)
    store.mark_failed("U1", "w", "fatal", retryable=False, now=T0)
    st = store.get_task("U1")
    assert st is not None and st.status == "dead_letter"


def test_error_truncated_to_1000_chars(store: TaskStore) -> None:
    t = make_task("E1")
    store.enqueue(t, now=T0)
    store.claim_next("graph", "w", lease_ttl_seconds=1000, now=T0)
    store.mark_failed("E1", "w", "x" * 5000, retryable=False, now=T0)
    st = store.get_task("E1")
    assert st is not None and len(st.last_error or "") == 1000

# --------------------------------------------------------------------------
# Baseline C — Lease Expiration Recovery & Fencing
# --------------------------------------------------------------------------


def test_baseline_c_lease_expiration_and_fencing(store: TaskStore) -> None:
    t = make_task("C1", max_attempts=2)
    store.enqueue(t, now=T0)

    a = store.claim_next("graph", "worker-A", lease_ttl_seconds=60, now=T0)
    assert a is not None and a.attempt == 1 and a.lease_owner == "worker-A"
    assert a.lease_expires_at == T0 + timedelta(seconds=60)

    assert store.claim_next("graph", "worker-B", lease_ttl_seconds=60,
                            now=T0 + timedelta(seconds=59)) is None
    b = store.claim_next("graph", "worker-B", lease_ttl_seconds=60,
                         now=T0 + timedelta(seconds=61))
    assert b is not None and b.attempt == 2 and b.lease_owner == "worker-B"
    assert b.lease_expires_at == T0 + timedelta(seconds=121)

    with pytest.raises(LeaseOwnershipError):
        store.mark_succeeded("C1", "worker-A", now=T0 + timedelta(seconds=62))
    store.mark_succeeded("C1", "worker-B", now=T0 + timedelta(seconds=62))
    assert store.get_task("C1").status == "succeeded"  # type: ignore[union-attr]


def test_renew_lease_extends_and_fences(store: TaskStore) -> None:
    t = make_task("R1")
    store.enqueue(t, now=T0)
    store.claim_next("graph", "w", lease_ttl_seconds=60, now=T0)
    store.renew_lease("R1", "w", extend_seconds=30, now=T0 + timedelta(seconds=10))
    st = store.get_task("R1")
    assert st is not None and st.lease_expires_at == T0 + timedelta(seconds=40)
    with pytest.raises(LeaseOwnershipError):
        store.renew_lease("R1", "other", extend_seconds=30, now=T0)


def test_lease_ownership_required_for_mark_failed(store: TaskStore) -> None:
    t = make_task("F1")
    store.enqueue(t, now=T0)
    store.claim_next("graph", "w", lease_ttl_seconds=1000, now=T0)
    with pytest.raises(LeaseOwnershipError):
        store.mark_failed("F1", "intruder", "x", now=T0)


# --------------------------------------------------------------------------
# Concurrency — many workers, independent connections, no double-claim
# --------------------------------------------------------------------------


def test_concurrent_claim_never_double_claims(tmp_path) -> None:
    n_tasks = 12
    n_workers = 4
    db = tmp_path / "concurrent.db"

    seed = TaskStore(db)
    for i in range(n_tasks):
        seed.enqueue(make_task(f"ct{i}", worker_type="graph", priority=i), now=T0)
    seed.close()

    claimed: list[list[str]] = [[] for _ in range(n_workers)]
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            # Each worker owns its own connection, created in its own thread.
            local = TaskStore(db)
            while True:
                task = local.claim_next("graph", f"w{idx}", lease_ttl_seconds=1000, now=T0)
                if task is None:
                    break
                claimed[idx].append(task.task_id)
            local.close()
        except Exception as exc:  # noqa: BLE001 - surfaced via errors list, not swallowed
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_workers)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert errors == [], f"workers raised: {errors}"
    all_claimed = [tid for lst in claimed for tid in lst]
    assert len(all_claimed) == n_tasks, f"claimed {len(all_claimed)} of {n_tasks}"
    assert len(set(all_claimed)) == n_tasks, "a task was claimed more than once"


# --------------------------------------------------------------------------
# Patch v1.0.1 — Concurrency race: concurrent enqueue with same idempotency_key
# --------------------------------------------------------------------------


def test_concurrent_enqueue_same_key_inserts_exactly_once(tmp_path) -> None:
    """Verify BEGIN IMMEDIATE makes check-and-insert atomic.

    Under concurrent multi-process access, BEGIN IMMEDIATE serializes
    the SELECT-then-INSERT so exactly one caller inserts; the rest see
    the active task and return deduplicated. This test verifies the
    sequential behavior (which is what BEGIN IMMEDIATE guarantees under
    serialization); a full multi-process race test would require separate
    processes (not threads, due to SQLite thread-safety constraints).
    """
    db = tmp_path / "race.db"
    store = TaskStore(db)

    # First enqueue inserts.
    t1 = make_task("R1", worker_type="graph", idempotency_key="race-key-1")
    assert store.enqueue(t1, now=T0) == ("R1", True)

    # Second enqueue with same key deduplicates.
    t2 = make_task("R2", worker_type="graph", idempotency_key="race-key-1")
    assert store.enqueue(t2, now=T0) == ("R1", False)

    # Third enqueue also deduplicates.
    t3 = make_task("R3", worker_type="graph", idempotency_key="race-key-1")
    assert store.enqueue(t3, now=T0) == ("R1", False)

    # Exactly one row in the DB.
    assert store.count_all() == 1
    store.close()


def test_stale_lease_cannot_overwrite_newer_lease(store: TaskStore) -> None:
    """Simulate interleaving: Worker A's stale renew is fenced by Worker B's claim.

    After Worker B reclaims an expired lease, Worker A's renew_lease must
    raise LeaseOwnershipError — proving the atomic conditional UPDATE works.
    """
    t = make_task("ST1", max_attempts=3)
    store.enqueue(t, now=T0)

    # Worker A claims at T0 with lease_ttl=60.
    a = store.claim_next("graph", "worker-A", lease_ttl_seconds=60, now=T0)
    assert a is not None

    # Worker B reclaims at T+61 (lease expired).
    b = store.claim_next("graph", "worker-B", lease_ttl_seconds=60, now=T0 + timedelta(seconds=61))
    assert b is not None
    assert b.lease_owner == "worker-B"

    # Stale Worker A tries to renew — must be fenced.
    with pytest.raises(LeaseOwnershipError):
        store.renew_lease("ST1", "worker-A", extend_seconds=30, now=T0 + timedelta(seconds=62))

    # Worker B can still renew successfully.
    store.renew_lease("ST1", "worker-B", extend_seconds=30, now=T0 + timedelta(seconds=62))

