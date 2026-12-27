"""Regression tests for Patch v1.3.1 cross-process maintenance lock & lightweight boundary.

All offline, ``tmp_path`` isolated. Cross-process cases spawn real child Python
interpreters holding ``maintenance_lock`` on ``<data_dir>/.maintenance.lock``.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from yggdrasil.runtime.cli import app as cli_app
from yggdrasil.storage.archiver import run_storage_archive
from yggdrasil.storage.gc import run_storage_gc
from yggdrasil.storage.lock import (
    LOCK_BUSY_MESSAGE,
    LOCK_FILENAME,
    MaintenanceLockError,
    maintenance_lock,
)
from yggdrasil.storage.rollup import run_storage_rollup

REPO_ROOT = Path(__file__).resolve().parents[2]


def _enter_lock(path: Path) -> None:
    with maintenance_lock(path):
        pass


def _assert_busy_immediately(fn) -> None:
    t0 = time.perf_counter()
    with pytest.raises(MaintenanceLockError, match=LOCK_BUSY_MESSAGE):
        fn()
    assert time.perf_counter() - t0 < 2.0, "lock acquisition must fail immediately (non-blocking)"


def test_maintenance_lock_basic_mutual_exclusion_and_file_persistence(tmp_path: Path) -> None:
    other_dir = tmp_path / "other"
    with maintenance_lock(tmp_path):
        lock_file = tmp_path / LOCK_FILENAME
        assert lock_file.is_file() and lock_file.stat().st_size >= 1
        _assert_busy_immediately(
            lambda: _enter_lock(tmp_path)
        )
        # Independent data directories do NOT contend with each other.
        with maintenance_lock(other_dir):
            pass
    # File is never unlinked, and lock can be re-acquired after release (and after error).
    assert lock_file.is_file()
    with pytest.raises(ValueError, match="boom"):
        with maintenance_lock(tmp_path):
            raise ValueError("boom")
    with maintenance_lock(tmp_path):
        pass


def test_dry_run_bypasses_lock_but_real_maintenance_raises(tmp_path: Path) -> None:
    with maintenance_lock(tmp_path):
        assert run_storage_gc(tmp_path, dry_run=True).dry_run is True
        assert run_storage_archive(tmp_path, dry_run=True).dry_run is True
        assert run_storage_rollup(tmp_path, dry_run=True).dry_run is True

        _assert_busy_immediately(lambda: run_storage_gc(tmp_path, dry_run=False))
        _assert_busy_immediately(lambda: run_storage_archive(tmp_path, dry_run=False))
        _assert_busy_immediately(lambda: run_storage_rollup(tmp_path, dry_run=False))

    # After release all three real maintenance functions succeed.
    assert run_storage_gc(tmp_path, dry_run=False).dry_run is False
    assert run_storage_archive(tmp_path, dry_run=False).dry_run is False
    assert run_storage_rollup(tmp_path, dry_run=False).dry_run is False


def test_same_process_threads_mutually_exclude_archive_and_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yggdrasil.storage.gc as gc_mod

    orig_gc_artifacts = gc_mod._gc_artifacts
    first_entered = threading.Event()
    release_first = threading.Event()
    state_lock = threading.Lock()
    active = 0
    max_active = 0

    def slow_tracked_gc_artifacts(*args, **kwargs):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            first_entered.set()
            assert release_first.wait(timeout=5.0)
            return orig_gc_artifacts(*args, **kwargs)
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(gc_mod, "_gc_artifacts", slow_tracked_gc_artifacts)

    results: list[str] = []
    errors: list[BaseException] = []

    def holder() -> None:
        try:
            run_storage_gc(tmp_path, dry_run=False)
            results.append("holder-ok")
        except BaseException as exc:  # noqa: BLE001 - collected for main assertion
            errors.append(exc)

    t1 = threading.Thread(target=holder)
    t1.start()
    try:
        assert first_entered.wait(timeout=5.0), "holder thread never entered GC critical section"

        # 8 threads simultaneously hammer archive / gc (cross-engine same lock).
        barrier = threading.Barrier(8)

        def contender(fn) -> None:
            try:
                barrier.wait(timeout=5.0)
                fn()
                results.append("unexpected-success")
            except MaintenanceLockError as exc:
                assert LOCK_BUSY_MESSAGE in str(exc)
                results.append("busy")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(
                target=contender,
                args=(
                    (lambda: run_storage_archive(tmp_path, dry_run=False))
                    if i % 2 == 0
                    else (lambda: run_storage_gc(tmp_path, dry_run=False)),
                ),
            )
            for i in range(8)
        ]
        for t in threads:
            t.start()
        # Contenders release each other via the 8-party barrier and immediately fail
        # non-blocking lock acquisition while holder still holds the lock.
        for t in threads:
            t.join(timeout=10.0)
        assert all(not t.is_alive() for t in threads)
        release_first.set()
    finally:
        release_first.set()
        t1.join(timeout=10.0)

    assert errors == []
    assert results.count("busy") == 8, f"expected 8 lock rejections, got {results}"
    assert results.count("holder-ok") == 1
    assert "unexpected-success" not in results
    assert max_active == 1


def _spawn_lock_holder(data_dir: Path, *, exit_mode: str) -> subprocess.Popen[str]:
    code = (
        "import sys, time\n"
        "from yggdrasil.storage.lock import maintenance_lock\n"
        "with maintenance_lock(sys.argv[1]):\n"
        "    print('LOCKED', flush=True)\n"
        "    if sys.argv[2] == 'stdin':\n"
        "        sys.stdin.readline()\n"
        "    else:\n"
        "        time.sleep(60)\n"
        "print('RELEASED', flush=True)\n"
    )
    env = dict(os.environ)
    src_dir = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = src_dir + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else src_dir
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(data_dir), exit_mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    return proc


def _read_line_with_timeout(proc: subprocess.Popen[str], timeout: float = 15.0) -> str:
    box: list[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        box.append(proc.stdout.readline())

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if not box:
        proc.kill()
        raise AssertionError("child process did not acquire lock in time")
    return box[0].strip()


@pytest.mark.parametrize("exit_mode", ["stdin", "kill"])
def test_real_cross_process_lock_blocks_maintenance_and_releases(tmp_path: Path, exit_mode: str) -> None:
    data_dir = tmp_path / "shared_data"
    data_dir.mkdir()
    proc = _spawn_lock_holder(data_dir, exit_mode=exit_mode)
    try:
        assert _read_line_with_timeout(proc) == "LOCKED"

        # 1) Real archive & GC from another process raise immediately while child holds lock.
        _assert_busy_immediately(lambda: run_storage_gc(data_dir, dry_run=False))
        _assert_busy_immediately(lambda: run_storage_archive(data_dir, dry_run=False))
        _assert_busy_immediately(lambda: run_storage_rollup(data_dir, dry_run=False))
        # Read-only dry-run still succeeds.
        assert run_storage_gc(data_dir, dry_run=True).dry_run is True

        # 2) CLI in this process colliding with the child process exits non-zero + Chinese hint.
        runner = CliRunner()
        for cmd in ("gc", "archive", "rollup"):
            res = runner.invoke(cli_app, ["--data-dir", str(data_dir), "storage", cmd])
            assert res.exit_code != 0, f"storage {cmd} unexpectedly succeeded under foreign lock"
            assert LOCK_BUSY_MESSAGE in res.output
        for cmd in ("gc", "archive", "rollup"):
            res_dry = runner.invoke(
                cli_app, ["--data-dir", str(data_dir), "storage", cmd, "--dry-run"]
            )
            assert res_dry.exit_code == 0, res_dry.output

        # 3) Release: graceful exit or hard kill (crash auto-release) -> parent immediately works.
        if exit_mode == "stdin":
            assert proc.stdin is not None
            proc.stdin.write("\n")
            proc.stdin.flush()
        else:
            proc.kill()
        rc = proc.wait(timeout=15.0)
        if exit_mode == "stdin":
            assert rc == 0
        assert _read_line_with_timeout(proc) in ("RELEASED", "")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10.0)

    assert run_storage_gc(data_dir, dry_run=False).dry_run is False
    assert run_storage_archive(data_dir, dry_run=False).dry_run is False


def test_export_plan_and_minimal_storage_never_depend_on_maintenance_lock() -> None:
    from yggdrasil.exporter.planner import plan_export

    plan = plan_export(REPO_ROOT / "sites", "target_static_html", sink="csv")
    assert "src/yggdrasil/storage/lock.py" not in plan.files
    assert "src/yggdrasil/storage/gc.py" not in plan.files

    guarded = [
        "src/yggdrasil/storage/__init__.py",
        "src/yggdrasil/storage/record_store.py",
        "src/yggdrasil/storage/artifact_store.py",
        "src/yggdrasil/runtime/workers/_dispatch.py",
    ]
    for rel in guarded:
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        mods: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.append(node.module)
        assert not any(
            m == "pyarrow" or m.startswith("pyarrow.")
            or "storage.lock" in m or m.endswith(".lock")
            for m in mods
        ), f"forbidden lock/pyarrow import in {rel}: {mods}"

    code = (
        "import sys; import yggdrasil.storage, yggdrasil.storage.record_store, "
        "yggdrasil.storage.artifact_store, yggdrasil.runtime.workers._dispatch; "
        "assert 'pyarrow' not in sys.modules; "
        "assert 'yggdrasil.storage.lock' not in sys.modules; "
        "print('LOCK_LIGHT_OK')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False
    )
    assert proc.returncode == 0 and "LOCK_LIGHT_OK" in proc.stdout, proc.stderr
