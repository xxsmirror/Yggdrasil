"""FastAPI application for the lightweight local console (``ygg ui``).

Importing this module requires the ``[ui]`` extra (``fastapi`` + ``uvicorn``).
Callers construct an isolated instance via :func:`create_app` with explicit
``data_dir`` and ``sites_dir`` so tests never touch real ``.ygg_data``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, Query
from fastapi.responses import FileResponse

from yggdrasil.ui import service

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_INDEX_HTML = _STATIC_DIR / "index.html"


def create_app(
    data_dir: str | Path = ".ygg_data",
    sites_dir: str | Path = "sites",
) -> FastAPI:
    """Build a FastAPI app bound to the given runtime data and sites directories."""
    data_path = Path(data_dir).resolve()
    sites_path = Path(sites_dir).resolve()

    app = FastAPI(
        title="Yggdrasil 本地控制台",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.data_dir = data_path
    app.state.sites_dir = sites_path

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        """Serve the warm paper-toned single-page console."""
        return FileResponse(str(_INDEX_HTML), media_type="text/html; charset=utf-8")

    @app.get("/api/overview")
    def api_overview() -> dict[str, Any]:
        """Return storage stats, 30 GB budget, site health and task counters."""
        return service.overview(data_path, sites_path)

    @app.get("/api/sites")
    def api_sites() -> list[dict[str, Any]]:
        """Return manifest summaries for all registered site plugins."""
        return service.list_sites(sites_path)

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
        q: str | None = None,
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, Any]:
        """Read-only query of hot ``records.db`` with filter options."""
        result = service.query_records(
            data_path,
            site_id=site_id or None,
            board=board or None,
            q=q or None,
            limit=limit,
        )
        known_sites = {s["site_id"] for s in service.list_sites(sites_path)}
        result["sites"] = sorted(set(result["sites"]) | known_sites)
        return result

    @app.get("/api/tasks")
    def api_tasks(
        limit: int = Query(default=30, ge=1, le=500),
        status: str | None = None,
    ) -> dict[str, Any]:
        """Read-only query of recent ``tasks.db`` ledger entries."""
        return service.query_tasks(data_path, limit=limit, status=status or None)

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
        return service.run_gc(data_path, dry_run=dry_run)

    @app.post("/api/actions/archive")
    def api_action_archive(
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Run cold-lake Parquet archive (optional ``{"dry_run": true}``)."""
        dry_run = bool(payload.get("dry_run", False)) if payload else False
        return service.run_archive(data_path, dry_run=dry_run)

    return app
