"""Local settings persistence and background auto-collection daemon for ``ygg ui``.

Pure stdlib + Pydantic (no FastAPI/uvicorn imports) so the scheduler logic can be
unit-tested offline with injected mocks and explicit UTC timestamps.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from yggdrasil.storage.lock import LOCK_BUSY_MESSAGE, MaintenanceLockError
from yggdrasil.ui import service

logger = logging.getLogger(__name__)

SETTINGS_FILENAME = "ui_settings.json"
DEFAULT_INITIAL_DELAY_SECONDS = 60.0

_SETTINGS_LOCK = threading.RLock()


class UISettingsFile(BaseModel):
    """Persisted ``ui_settings.json`` payload (switches + last-run bookkeeping)."""

    model_config = ConfigDict(extra="ignore")

    auto_collect_enabled: bool = True
    check_interval_minutes: int = Field(default=30, ge=1, le=1440)
    auto_maintenance_enabled: bool = False
    last_auto_run_at: str | None = None
    last_auto_status: str = "idle"
    last_auto_message: str = ""
    last_maintenance_at: str | None = None


class UISettingsPatch(BaseModel):
    """Partial update accepted by ``POST /api/settings``."""

    model_config = ConfigDict(extra="forbid")

    auto_collect_enabled: bool | None = None
    check_interval_minutes: int | None = Field(default=None, ge=1, le=1440)
    auto_maintenance_enabled: bool | None = None


def settings_path(data_dir: str | Path) -> Path:
    """Return the ``ui_settings.json`` path for ``data_dir``."""
    return Path(data_dir) / SETTINGS_FILENAME


def _write_settings_file(data_dir: Path, payload: UISettingsFile) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    target = settings_path(data_dir)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(
        json.dumps(payload.model_dump(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, target)


def load_settings_file(data_dir: str | Path) -> UISettingsFile:
    """Read persisted settings, falling back to safe defaults if absent/corrupt."""
    path = settings_path(data_dir)
    with _SETTINGS_LOCK:
        if not path.is_file():
            return UISettingsFile()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return UISettingsFile()
            return UISettingsFile.model_validate(raw)
        except (OSError, ValueError):
            logger.warning("Invalid UI settings file %s; using defaults", path, exc_info=True)
            return UISettingsFile()


def save_settings_patch(data_dir: str | Path, patch: UISettingsPatch) -> UISettingsFile:
    """Atomically merge non-None switch fields into ``ui_settings.json``."""
    root = Path(data_dir)
    updates = patch.model_dump(exclude_unset=True, exclude_none=True)
    with _SETTINGS_LOCK:
        current = load_settings_file(root)
        merged = current.model_copy(update=updates)
        _write_settings_file(root, merged)
        return merged


class AutoCollectDaemon:
    """Lightweight daemon thread driving periodic collection and daily maintenance.

    First check happens ~``initial_delay_seconds`` after start; subsequent checks
    every ``check_interval_minutes``. Collection deduplication is delegated to the
    existing scheduler time-bucket idempotency keys. Daily maintenance runs at most
    once per local calendar day (persisted via ``last_maintenance_at``).
    """

    def __init__(
        self,
        data_dir: str | Path,
        sites_dir: str | Path,
        *,
        initial_delay_seconds: float = DEFAULT_INITIAL_DELAY_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.sites_dir = Path(sites_dir)
        self.initial_delay_seconds = max(0.0, float(initial_delay_seconds))
        self._clock = clock or (lambda: datetime.now(UTC))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._status_lock = threading.Lock()

    def start(self) -> None:
        """Start the daemon thread once (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="ygg-ui-auto-collect",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal graceful thread stop and wait briefly for it to exit."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def is_running(self) -> bool:
        """Return whether the background daemon thread is currently alive."""
        return self._thread is not None and self._thread.is_alive()

    def notify_settings_changed(self) -> None:
        """Reserved hook for settings changes (loop re-reads interval each cycle)."""

    def _loop(self) -> None:
        deadline = time.monotonic() + self.initial_delay_seconds
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining > 0:
                # Short slices keep shutdown responsive (stop_event wakes immediately).
                self._stop_event.wait(min(remaining, 1.0))
                continue
            try:
                self.run_check_once()
            except Exception:  # noqa: BLE001 - daemon thread must survive errors
                logger.exception("Background auto-collect check raised unexpectedly")
            interval_seconds = load_settings_file(self.data_dir).check_interval_minutes * 60.0
            deadline = time.monotonic() + max(60.0, interval_seconds)

    @staticmethod
    def _maintenance_done_today(payload: UISettingsFile, now_utc: datetime) -> bool:
        if not payload.last_maintenance_at:
            return False
        try:
            last_dt = datetime.fromisoformat(payload.last_maintenance_at)
        except ValueError:
            return False
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=UTC)
        return last_dt.astimezone().date() == now_utc.astimezone().date()

    def run_check_once(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Run one due check respecting current persisted switches (no real sleep)."""
        now_utc = now or self._clock()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)

        current = load_settings_file(self.data_dir)
        ran_collect = bool(current.auto_collect_enabled)
        ran_maintenance = bool(current.auto_maintenance_enabled) and not self._maintenance_done_today(
            current, now_utc
        )
        if not ran_collect and not ran_maintenance:
            return {
                "ran_collect": False,
                "ran_maintenance": False,
                "status": "skipped",
                "message": "自动采集已关闭（或今日维护已完成）。",
            }

        ok_flags: list[bool] = []
        notes: list[str] = []

        if ran_collect:
            c_res = service.run_collect_once(self.data_dir, self.sites_dir)
            busy = bool(c_res.get("running")) and not c_res.get("started")
            ok_flags.append(bool(c_res.get("ok")) or busy)
            notes.append(str(c_res.get("message") or "采集已触发"))

        maintenance_at: str | None = None
        maintenance_skipped = False
        if ran_maintenance:
            # Mark attempted first-day slot after attempt completes (persisted below),
            # so a failing archive step does not spin every interval all day.
            # Exception: when another maintenance task holds the directory lock,
            # skip cleanly (log only) WITHOUT consuming today's maintenance slot.
            a_res: dict[str, Any] | None = None
            g_res: dict[str, Any] | None = None
            try:
                a_res = service.run_archive(self.data_dir, dry_run=False)
            except MaintenanceLockError as exc:
                maintenance_skipped = True
                logger.warning("自动归档撞锁跳过：%s", exc)
            except Exception as exc:  # noqa: BLE001 - surfaced in status message
                a_res = {"ok": False, "message": f"自动归档异常：{type(exc).__name__}: {exc}"}

            if not maintenance_skipped:
                try:
                    g_res = service.run_gc(self.data_dir, dry_run=False)
                except MaintenanceLockError as exc:
                    maintenance_skipped = True
                    logger.warning("自动清理撞锁跳过：%s", exc)
                except Exception as exc:  # noqa: BLE001 - surfaced in status message
                    g_res = {"ok": False, "message": f"自动清理异常：{type(exc).__name__}: {exc}"}

            if maintenance_skipped or a_res is None or g_res is None:
                ran_maintenance = False
                notes.append(f"每日维护已跳过（{LOCK_BUSY_MESSAGE}），稍后周期再试。")
            else:
                ok_flags.extend([bool(a_res.get("ok")), bool(g_res.get("ok"))])
                notes.append(f"每日维护：归档{'成功' if a_res.get('ok') else '未成功'}、"
                             f"清理{'成功' if g_res.get('ok') else '未成功'}")
                maintenance_at = now_utc.isoformat()

        status_text = (
            "ok" if all(ok_flags) else ("partial" if any(ok_flags) else "failed")
        )
        message = "；".join(notes)[:1000]
        self._persist_status(now_utc.isoformat(), status_text, message, maintenance_at)
        return {
            "ran_collect": ran_collect,
            "ran_maintenance": ran_maintenance,
            "status": status_text,
            "message": message,
        }

    def _persist_status(
        self,
        run_at_iso: str,
        status_text: str,
        message: str,
        maintenance_at: str | None,
    ) -> None:
        with self._status_lock, _SETTINGS_LOCK:
            current = load_settings_file(self.data_dir)
            updates: dict[str, Any] = {
                "last_auto_run_at": run_at_iso,
                "last_auto_status": status_text,
                "last_auto_message": message,
            }
            if maintenance_at is not None:
                updates["last_maintenance_at"] = maintenance_at
            _write_settings_file(self.data_dir, current.model_copy(update=updates))

    def status_dict(self) -> dict[str, Any]:
        """Return settings fields plus last auto-run metadata for the API."""
        current = load_settings_file(self.data_dir)
        data = current.model_dump()
        data["daemon_running"] = self.is_running()
        return data
