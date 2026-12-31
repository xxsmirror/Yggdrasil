"""FastAPI application for the lightweight local console (``ygg ui``).

Importing this module requires the ``[ui]`` extra (``fastapi`` + ``uvicorn``).
Callers construct an isolated instance via :func:`create_app` with explicit
``data_dir`` and ``sites_dir`` so tests never touch real ``.ygg_data``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

from yggdrasil.storage.lock import MaintenanceLockError
from yggdrasil.ui import service
from yggdrasil.ui.automation import AutoCollectDaemon, UISettingsPatch, save_settings_patch

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_INDEX_HTML = _STATIC_DIR / "index.html"


def create_app(
    data_dir: str | Path = ".ygg_data",
    sites_dir: str | Path = "sites",
    *,
    shutdown_callback: Callable[[], None] | None = None,
) -> FastAPI:
    """Build a FastAPI app bound to the given runtime data and sites directories."""
    data_path = Path(data_dir).resolve()
    sites_path = Path(sites_dir).resolve()
    auto_daemon = AutoCollectDaemon(data_path, sites_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        auto_daemon.start()
        try:
            yield
        finally:
            auto_daemon.stop()

    app = FastAPI(
        title="Yggdrasil 个人数据台",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.data_dir = data_path
    app.state.sites_dir = sites_path
    app.state.auto_daemon = auto_daemon
    app.state.shutdown_callback = shutdown_callback
    app.state.uvicorn_server = None

    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        """Lightweight readiness probe used by local launcher scripts."""
        return {"status": "ok", "pid": os.getpid(), "service": "ygg-ui"}

    @app.get("/api/settings")
    def api_get_settings() -> dict[str, Any]:
        """Return auto-collect switches and last automatic run status."""
        return app.state.auto_daemon.status_dict()

    @app.post("/api/settings")
    def api_post_settings(
        payload: UISettingsPatch | None = Body(default=None),
    ) -> dict[str, Any]:
        """Persist updated auto-collect switches and return current status."""
        if payload is not None:
            save_settings_patch(data_path, payload)
        app.state.auto_daemon.notify_settings_changed()
        return app.state.auto_daemon.status_dict()

    @app.post("/api/system/shutdown")
    def api_system_shutdown() -> dict[str, Any]:
        """Request graceful shutdown of this local ``ygg ui`` server process."""
        app.state.auto_daemon.stop()
        server = getattr(app.state, "uvicorn_server", None)
        if server is not None:
            server.should_exit = True
        if app.state.shutdown_callback is not None:
            app.state.shutdown_callback()
        return {
            "ok": True,
            "status": "shutting_down",
            "pid": os.getpid(),
            "message": "本地后台服务正在优雅退出，本页面稍后关闭即可。",
        }

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        """Serve the warm paper-toned single-page console."""
        return FileResponse(str(_INDEX_HTML), media_type="text/html; charset=utf-8")

    @app.get("/api/overview")
    def api_overview() -> dict[str, Any]:
        """Return storage stats, 30 GB budget, site health and task counters."""
        return service.overview(data_path, sites_path)

    @app.get("/api/sites")
    def api_sites(include_test_targets: bool = False) -> list[dict[str, Any]]:
        """Return manifest summaries (test-target pool hidden unless requested)."""
        return service.list_sites(
            sites_path, include_test_targets=include_test_targets
        )

    @app.get("/api/sites/runs")
    def api_site_runs() -> dict[str, Any]:
        """Return per-site background collection run states."""
        return {"runs": service.get_site_run_states()}

    @app.post("/api/sites/{site_id}/run")
    def api_site_run(
        site_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Start a real single-site collection in the background (non-blocking)."""
        action = payload.get("action") if payload else None
        limit = payload.get("limit") if payload else None
        action_str = str(action).strip() if action is not None else None
        return service.start_site_run(
            site_id,
            action=action_str or None,
            limit=limit,
            sites_dir=sites_path,
            data_dir=data_path,
        )

    @app.post("/api/sites/{site_id}/test")
    def api_site_test(
        site_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Run an isolated on-demand site check (does not touch production DBs)."""
        action = payload.get("action") if payload else None
        action_str = str(action).strip() if action is not None else None
        return service.test_site(
            site_id,
            action=action_str or None,
            sites_dir=sites_path,
            data_dir=data_path,
        )

    @app.get("/api/records")
    def api_records(
        site_id: str | None = None,
        board: str | None = None,
        pool: str | None = None,
        archetype: str | None = None,
        q: str | None = None,
        limit: int = Query(default=15, ge=1, le=500),
    ) -> dict[str, Any]:
        """Read-only query of hot ``records.db`` with filter options."""
        result = service.query_records(
            data_path,
            site_id=site_id or None,
            board=board or None,
            pool=pool or None,
            archetype=archetype or None,
            q=q or None,
            limit=limit,
        )
        known_sites = {
            s["site_id"]
            for s in service.list_sites(sites_path, include_test_targets=True)
        }
        result["sites"] = sorted(set(result["sites"]) | known_sites)
        return result

    @app.get("/api/records/{record_id}")
    def api_record_detail(record_id: str) -> dict[str, Any]:
        """Return one full record (including cleaned ``content_markdown``)."""
        detail = service.get_record_detail(data_path, record_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="record not found")
        return detail

    @app.get("/api/tasks")
    def api_tasks(
        limit: int = Query(default=30, ge=1, le=500),
        status: str | None = None,
    ) -> dict[str, Any]:
        """Read-only query of recent ``tasks.db`` ledger entries."""
        return service.query_tasks(data_path, limit=limit, status=status or None)

    @app.get("/api/tasks/queue")
    def api_tasks_queue() -> dict[str, Any]:
        """Return grouped pending task counts by site/worker/action."""
        return service.queue_pending_groups(data_path)

    @app.post("/api/tasks/purge")
    def api_tasks_purge(
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Preview or apply pending-only task purge (dry_run defaults to True)."""
        data = payload or {}
        dry_run = bool(data.get("dry_run", True))
        site_id = data.get("site_id")
        worker_type = data.get("worker_type")
        action = data.get("action")
        return service.purge_pending_tasks(
            data_path,
            site_id=str(site_id).strip() if site_id else None,
            worker_type=str(worker_type).strip() if worker_type else None,
            action=str(action).strip() if action else None,
            dry_run=dry_run,
        )

    @app.post("/api/actions/collect")
    def api_action_collect() -> dict[str, Any]:
        """Trigger one full-site schedule dispatch + watch worker pool run."""
        return service.run_collect_once(data_path, sites_path)

    @app.post("/api/actions/gc")
    def api_action_gc(
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Run storage lifecycle GC (optional ``{"dry_run": true}``)."""
        dry_run = bool(payload.get("dry_run", False)) if payload else False
        try:
            return service.run_gc(data_path, dry_run=dry_run)
        except MaintenanceLockError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/actions/archive")
    def api_action_archive(
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Run cold-lake Parquet archive (optional ``{"dry_run": true}``)."""
        dry_run = bool(payload.get("dry_run", False)) if payload else False
        try:
            return service.run_archive(data_path, dry_run=dry_run)
        except MaintenanceLockError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app
