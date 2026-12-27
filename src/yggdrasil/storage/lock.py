"""Cross-process, non-blocking storage maintenance lock (stdlib only).

``maintenance_lock(data_dir)`` guards destructive maintenance runs
(archive / rollup / GC with ``dry_run=False``) across both threads and
processes sharing the same ``data_dir``:

- A per-directory in-process ``threading.Lock`` serializes threads inside
  the same interpreter without relying on OS same-process lock semantics.
- ``<data_dir>/.maintenance.lock`` is locked non-blockingly for 1 byte via
  ``msvcrt.locking`` on Windows and ``fcntl.flock(LOCK_EX | LOCK_NB)`` on
  POSIX. The OS releases the file lock automatically when the process exits
  or crashes; the lock file itself is intentionally never unlinked (unlinking
  an active lock file breaks mutual exclusion).

Pure stdlib, zero ``pyarrow`` dependency. Only imported by maintenance
engines (``archiver.py`` / ``rollup.py`` / ``gc.py``), UI and CLI — never by
``storage/__init__.py``, ``record_store.py``, ``artifact_store.py`` or
``_dispatch.py`` so ``ygg-export`` stays minimal.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK_FILENAME = ".maintenance.lock"
LOCK_BUSY_MESSAGE = "数据目录正有其他存储维护任务在运行，请稍后再试"


class MaintenanceLockError(RuntimeError):
    """Raised immediately when another maintenance task holds the directory lock."""

    def __init__(self, message: str = LOCK_BUSY_MESSAGE) -> None:
        super().__init__(message)


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock_for(root: Path) -> threading.Lock:
    key = str(root.resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _lock_file_os(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file_os(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def maintenance_lock(data_dir: str | Path) -> Iterator[None]:
    """Acquire the non-blocking data-directory maintenance lock.

    Raises :class:`MaintenanceLockError` immediately if another thread or
    process holds the lock; always releases both locks on exit, exception, or
    early ``return`` inside the ``with`` block.
    """
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    thread_lock = _thread_lock_for(root)
    if not thread_lock.acquire(blocking=False):
        raise MaintenanceLockError()

    fd: int | None = None
    locked = False
    try:
        fd = os.open(str(root / LOCK_FILENAME), os.O_CREAT | os.O_RDWR)
        if os.fstat(fd).st_size < 1:
            os.write(fd, b"\0")
            os.fsync(fd)
        try:
            _lock_file_os(fd)
        except OSError as exc:
            raise MaintenanceLockError() from exc
        locked = True
        yield
    finally:
        if fd is not None:
            if locked:
                try:
                    _unlock_file_os(fd)
                except OSError:
                    pass  # OS already released / descriptor invalid; closing below.
            os.close(fd)
        thread_lock.release()
