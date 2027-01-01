"""FastAPI application for the lightweight local console (``ygg ui``).

Importing this module requires the ``[ui]`` extra (``fastapi`` + ``uvicorn``).
Callers construct an isolated instance via :func:`create_app` with explicit
``data_dir`` and ``sites_dir`` so tests never touch real ``.ygg_data``.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from yggdrasil.storage.lock import MaintenanceLockError
from yggdrasil.ui import service
from yggdrasil.ui.automation import AutoCollectDaemon, UISettingsPatch, save_settings_patch

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_INDEX_HTML = _STATIC_DIR / "index.html"
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_WRITE_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})


def _parse_host_header(host_header: str | None) -> tuple[str, str | None] | None:
    """Parse a ``Host`` header into ``(hostname, port)``; reject malformed values."""
    if not host_header:
        return None
    raw = host_header.strip().lower()
    if not raw:
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 1:
            return None
        hostname = raw[1:end]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return None
            return hostname, rest[1:]
        return hostname, None
    if raw.count(":") > 1:
        return None
    if ":" in raw:
        hostname, port = raw.rsplit(":", 1)
        if not hostname or not port.isdigit():
            return None
        return hostname, port
    return raw, None


def _host_is_loopback(host_header: str | None) -> bool:
    parsed = _parse_host_header(host_header)
    return parsed is not None and parsed[0] in _LOOPBACK_HOSTNAMES


def _same_origin_local(
    url: str, host_header: str | None, *, allow_non_loopback: bool
) -> bool:
    """Validate an ``Origin``/``Referer`` value against the request ``Host``."""
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False
    if not host_header or parsed.netloc.lower() != host_header.strip().lower():
        return False
    parsed_host = _parse_host_header(parsed.netloc)
    if parsed_host is None:
        return False
    if allow_non_loopback:
        return True
    return parsed_host[0] in _LOOPBACK_HOSTNAMES


def _extract_auth_token(header_value: str | None) -> str | None:
    """Extract a bearer/token credential from an ``Authorization`` header."""
    if not header_value:
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() not in {"bearer", "token"}:
        return None
    token = parts[1].strip()
    return token or None


def _payload_dry_run(payload: dict[str, Any] | None) -> bool:
    """Destructive endpoints default to ``dry_run=True`` unless explicitly false."""
    if not payload:
        return True
    value = payload.get("dry_run", True)
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "off"}
    return bool(value)


def create_app(
    data_dir: str | Path = ".ygg_data",
    sites_dir: str | Path = "sites",
    *,
    shutdown_callback: Callable[[], None] | None = None,
    auth_token: str | None = None,
) -> FastAPI:
    """Build a FastAPI app bound to the given runtime data and sites directories."""
    data_path = Path(data_dir).resolve()
    sites_path = Path(sites_dir).resolve()
    auto_daemon = AutoCollectDaemon(data_path, sites_path)
    resolved_auth_token = (
        auth_token if auth_token is not None else os.environ.get("YGG_UI_AUTH_TOKEN")
    )
    if resolved_auth_token is not None:
        resolved_auth_token = resolved_auth_token.strip() or None
    csrf_token = secrets.token_urlsafe(32)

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
    app.state.csrf_token = csrf_token
    app.state.auth_token = resolved_auth_token

    @app.middleware("http")
    async def local_security_middleware(
        request: Request, call_next: Callable[[Request], Any]
    ) -> Any:
        """Enforce loopback Host, optional auth, and CSRF protections (H5)."""
        host_header = request.headers.get("host")
        allow_non_loopback = bool(resolved_auth_token)
        if not allow_non_loopback and not _host_is_loopback(host_header):
            return JSONResponse(
                {"detail": "forbidden host: local console only accepts loopback"},
                status_code=403,
            )
        if resolved_auth_token:
            supplied = _extract_auth_token(request.headers.get("authorization"))
            if supplied is None or not secrets.compare_digest(
                supplied, resolved_auth_token
            ):
                return JSONResponse(
                    {"detail": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        if request.method in _WRITE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None and not _same_origin_local(
                origin, host_header, allow_non_loopback=allow_non_loopback
            ):
                return JSONResponse(
                    {"detail": "forbidden origin"}, status_code=403
                )
            referer = request.headers.get("referer")
            if referer is not None and not _same_origin_local(
                referer, host_header, allow_non_loopback=allow_non_loopback
            ):
                return JSONResponse(
                    {"detail": "forbidden referer"}, status_code=403
                )
            content_type = request.headers.get("content-type", "")
            if content_type.split(";")[0].strip().lower() != "application/json":
                return JSONResponse(
                    {"detail": "content-type must be application/json"},
                    status_code=403,
                )
            supplied_csrf = request.headers.get("x-ygg-token")
            if not supplied_csrf or not secrets.compare_digest(
                supplied_csrf, csrf_token
            ):
                return JSONResponse(
                    {"detail": "missing or invalid X-YGG-Token"},
                    status_code=403,
                )
        return await call_next(request)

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
    def index() -> HTMLResponse:
        """Serve the warm paper-toned console with a per-process CSRF token."""
        html = _INDEX_HTML.read_text(encoding="utf-8")
        html = html.replace("__YGG_CSRF_TOKEN__", app.state.csrf_token)
        return HTMLResponse(content=html, media_type="text/html")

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
        dry_run = _payload_dry_run(data)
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
        """Run storage lifecycle GC (dry_run defaults to True)."""
        dry_run = _payload_dry_run(payload)
        try:
            return service.run_gc(data_path, dry_run=dry_run)
        except MaintenanceLockError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/actions/archive")
    def api_action_archive(
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Run cold-lake Parquet archive (dry_run defaults to True)."""
        dry_run = _payload_dry_run(payload)
        try:
            return service.run_archive(data_path, dry_run=dry_run)
        except MaintenanceLockError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return app
