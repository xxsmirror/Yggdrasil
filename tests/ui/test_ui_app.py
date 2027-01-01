"""Offline tests for the optional local web console (`ygg ui` and FastAPI app).

Uses FastAPI ``TestClient`` + ``tmp_path`` isolated databases/directories only.
Never touches real ``.ygg_data`` or the real Windows desktop.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from yggdrasil.contracts.record import Record
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.cli import app as cli_app
from yggdrasil.runtime.runner import PoolStats
from yggdrasil.runtime.site_test import SiteTestReport
from yggdrasil.storage.record_store import RecordStore
from yggdrasil.storage.task_store import TaskStore
from yggdrasil.ui import service
from yggdrasil.ui.app import create_app
from yggdrasil.ui.automation import AutoCollectDaemon

REPO_ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LOCAL_BASE_URL = "http://127.0.0.1:8765"


def _client(app: Any) -> TestClient:
    """Loopback TestClient carrying valid CSRF token and JSON content type."""
    return TestClient(
        app,
        base_url=LOCAL_BASE_URL,
        headers={
            "Content-Type": "application/json",
            "X-YGG-Token": app.state.csrf_token,
        },
    )


def _write_site(
    sites_dir: Path,
    site_id: str,
    *,
    proxy_mode: str = "inherit",
    mode: str = "full",
    schedules: list[dict[str, Any]] | None = None,
    entry_action: str = "poll",
    rpm: int = 20,
    pool: str | None = None,
    archetype: str | None = None,
) -> None:
    d = sites_dir / site_id
    d.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "site_id": site_id,
        "name": site_id,
        "version": "1.0",
        "mode": mode,
        "proxy_mode": proxy_mode,
        "workers": ["watch"],
        "capabilities": ["http", "rate_limit", "retry"],
        "external_bins": [],
        "rate_limit": {"requests_per_minute": rpm, "max_concurrency": 2},
        "default_sinks": ["json"],
        "export": {
            "entry_worker": "watch",
            "entry_action": entry_action,
            "default_sink": "json",
            "extra_assets": [],
        },
        "schedules": schedules or [],
    }
    if pool is not None:
        manifest["pool"] = pool
    if archetype is not None:
        manifest["archetype"] = archetype
    (d / "manifest.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8"
    )


def _seed_records(data_dir: Path) -> None:
    store = RecordStore(data_dir / "records.db")
    rows = [
        (
            "r1",
            "alpha_rank",
            "item-1",
            T0,
            {
                "board": "hot",
                "rank": 1,
                "title": "Alpha 榜首甲",
                "url": "https://example.com/a1",
                "metric_name": "heat",
                "metric_value": 9800,
                "summary": "午间科技热点摘要",
                "tags": ["热榜", "科技"],
            },
        ),
        (
            "r2",
            "alpha_rank",
            "item-2",
            T0 + timedelta(minutes=5),
            {
                "board": "new",
                "rank": 3,
                "title": "Alpha 新品乙",
                "url": "https://example.com/a2",
                "metric_name": "heat",
                "metric_value": 520,
                "summary": "新品首发观察",
                "tags": ["新品"],
            },
        ),
        (
            "r3",
            "beta_feed",
            "doc-9",
            T0 + timedelta(minutes=10),
            {
                "title": "Overseas Async Notes",
                "url": "https://example.org/post/9",
                "summary": "Python concurrency deep dive",
                "tags": [],
            },
        ),
    ]
    try:
        for rid, sid, ekey, ts, payload in rows:
            store.save(
                Record(
                    record_id=rid,
                    site_id=sid,
                    task_id="seed-task",
                    schema_id="ranking.item",
                    schema_version="1.0",
                    entity_key=ekey,
                    content_hash="a" * 64,
                    data=payload,
                    extracted_at=ts,
                )
            )
    finally:
        store.close()


def _make_task(
    site_id: str,
    action: str,
    key: str,
    now: datetime,
    max_attempts: int = 3,
    worker_type: str = "watch",
) -> Task:
    return Task(
        task_id=key,
        site_id=site_id,
        worker_type=worker_type,  # type: ignore[arg-type]
        action=action,
        idempotency_key=key,
        priority=10,
        max_attempts=max_attempts,
        next_run_at=now,
        created_at=now,
        updated_at=now,
    )


def _seed_tasks(data_dir: Path) -> None:
    store = TaskStore(data_dir / "tasks.db")
    try:
        # retry_wait task (watch)
        store.enqueue(_make_task("alpha_rank", "poll", "t-retry", T0), now=T0)
        store.claim_next("watch", "w1", now=T0)
        store.mark_failed("t-retry", "w1", "HTTP 503 Service Unavailable", retryable=True, now=T0)
        # dead_letter task (graph, isolated from watch claiming)
        store.enqueue(
            _make_task("beta_feed", "fetch_page", "t-dead", T0, max_attempts=1, worker_type="graph"),
            now=T0,
        )
        store.claim_next("graph", "w1", now=T0)
        store.mark_failed("t-dead", "w1", "HTTP 404 Not Found", retryable=True, now=T0)
        # succeeded task (graph; t-dead already dead_letter so this claim picks t-ok)
        store.enqueue(
            _make_task("alpha_rank", "poll", "t-ok", T0 + timedelta(hours=1), worker_type="graph"),
            now=T0 + timedelta(hours=1),
        )
        store.claim_next("graph", "w2", now=T0 + timedelta(hours=1))
        store.mark_succeeded("t-ok", "w2", now=T0 + timedelta(hours=1, minutes=2))
    finally:
        store.close()


@pytest.fixture
def env(tmp_path: Path) -> dict[str, Path]:
    sites_dir = tmp_path / "sites"
    data_dir = tmp_path / "data"
    sites_dir.mkdir()
    data_dir.mkdir()
    _write_site(
        sites_dir,
        "alpha_rank",
        proxy_mode="direct",
        rpm=15,
        schedules=[
            {"action": "poll", "worker": "watch", "interval_seconds": 3600},
            {"action": "top_board", "worker": "watch", "interval_seconds": 7200},
        ],
    )
    _write_site(
        sites_dir,
        "beta_feed",
        proxy_mode="inherit",
        mode="lite",
        entry_action="fetch_page",
        rpm=30,
    )
    _seed_records(data_dir)
    _seed_tasks(data_dir)
    return {"data_dir": data_dir, "sites_dir": sites_dir}


@pytest.fixture
def client(env: dict[str, Path]) -> TestClient:
    app = create_app(data_dir=env["data_dir"], sites_dir=env["sites_dir"])
    return _client(app)


def test_pyproject_ui_group_and_core_lightweight() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    core = " ".join(project["dependencies"]).lower()
    assert "fastapi" not in core and "uvicorn" not in core
    groups = project["optional-dependencies"]
    assert groups["ui"] == ["fastapi>=0.115", "uvicorn>=0.30"]
    all_deps = " ".join(groups["all"]).lower()
    assert "fastapi" in all_deps and "uvicorn" in all_deps


def test_exporter_plan_never_bundles_ui() -> None:
    from yggdrasil.exporter.planner import plan_export

    plan = plan_export(REPO_ROOT / "sites", "target_static_html", sink="csv")
    dump = str(vars(plan)).lower()
    assert "src/yggdrasil/ui" not in dump
    assert "fastapi" not in dump and "uvicorn" not in dump


def test_index_serves_warm_paper_page(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    html = resp.text
    for color in ("#F6F3EC", "#FCFBF7", "#E4DDD0", "#2B2926"):
        assert color in html
    for label in (
        "Yggdrasil · 个人数据台",
        "多平台数据自动采集与本地归档控制台",
        "立即采集全部站点",
        "清理过期缓存",
        "归档历史数据",
        "先看效果（不真删/不真改）",
        "? 使用说明",
        "排队中",
        "重试中",
        "彻底失败",
        "自动定时采集",
        "上次自动执行",
        "体检",
        "入库抽检台",
        "最近任务与报错",
        "业务池",
        "全部业务",
        "显示测试站点",
        "复制命令",
        "查看排队分布",
        "折叠表格",
    ):
        assert label in html, f"missing UI label: {label}"
    # Slice 12B defaults: test targets hidden, records limit 15, scroll container.
    assert re.search(r'id="chk-show-tests"\s*/>', html)
    assert 'id="chk-show-tests" checked' not in html
    assert '<option value="15" selected>15 条</option>' in html
    assert "max-height: 460px" in html and "overflow-y: auto" in html
    assert 'id="records-scroll"' in html and 'id="record-drawer"' in html
    # Preview checkbox is checked by default for accident prevention.
    assert re.search(r'id="chk-dry-run"[^>]*\schecked', html)
    # Jargon / raw CLI formula removed from user-facing copy.
    for banned in (
        "温润米纸实验台 · 本地控制台",
        "schedule run --once",
        "空间回收 GC",
        "冷湖归档",
        "死信",
        "仅预演（dry-run",
    ):
        assert banned not in html, f"outdated jargon still present: {banned}"
    assert "国内直连" in html and "走代理" in html
    # Zero external frontend build/CDN dependency.
    assert "https://cdn." not in html and "<script src=" not in html


def test_overview_endpoint(client: TestClient) -> None:
    resp = client.get("/api/overview")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body["storage"]["layers"]) >= {"db", "lake", "artifacts"}
    assert body["budget"]["limit_bytes"] == 30 * 1024**3
    assert body["budget"]["used_bytes"] == body["storage"]["total_bytes"]
    assert body["task_counts"]["succeeded"] == 1
    assert body["task_counts"]["retry_wait"] == 1
    assert body["task_counts"]["dead_letter"] == 1
    by_id = {s["site_id"]: s for s in body["sites"]}
    assert by_id["alpha_rank"]["health"]["last_status"] == "succeeded"
    assert by_id["beta_feed"]["health"]["failed"] == 1


def test_sites_endpoint(client: TestClient) -> None:
    resp = client.get("/api/sites")
    assert resp.status_code == 200
    sites = resp.json()
    assert {s["site_id"] for s in sites} == {"alpha_rank", "beta_feed"}
    alpha = next(s for s in sites if s["site_id"] == "alpha_rank")
    assert alpha["mode"] == "full"
    assert alpha["proxy_mode"] == "direct"
    assert alpha["requests_per_minute"] == 15
    assert alpha["actions"] == ["poll", "top_board"]
    assert [sc["action"] for sc in alpha["schedules"]] == ["poll", "top_board"]
    assert alpha["pool"] == "default"
    assert alpha["archetype"] == "snapshot"
    assert alpha["action_workers"] == {"poll": "watch", "top_board": "watch"}
    beta = next(s for s in sites if s["site_id"] == "beta_feed")
    assert beta["actions"] == ["fetch_page"]
    assert beta["pool"] == "default"
    assert beta["archetype"] == "snapshot"


def test_site_test_endpoint_success_and_isolation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}
    fake_records = [
        Record(
            record_id=f"p{i}",
            site_id="alpha_rank",
            task_id="test-task",
            schema_id="ranking.item",
            schema_version="1.0",
            entity_key=f"item-{i}",
            content_hash="b" * 64,
            data={"board": "hot", "rank": i + 1, "title": f"体检条目{i + 1}", "metric_value": 100 - i},
            extracted_at=T0,
        )
        for i in range(7)
    ]
    snap = tmp_path / "snap_sample.html"
    snap.write_text("<html>ok</html>", encoding="utf-8")

    def fake_run_site_test(site_id: str, action: str | None = None, **kwargs: Any) -> SiteTestReport:
        captured.update(site_id=site_id, action=action, **kwargs)
        return SiteTestReport(
            site_id=site_id,
            action=action or "poll",
            worker_type="watch",
            proxy_mode="direct",
            ok=True,
            status="succeeded",
            elapsed_seconds=0.42,
            records=fake_records,
            artifact_paths=[snap],
        )

    monkeypatch.setattr(service, "run_site_test", fake_run_site_test)
    before_files = {p.name for p in (tmp_path / "data").iterdir()}

    resp = client.post("/api/sites/alpha_rank/test", json={"action": "top_board"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["status"] == "succeeded"
    assert body["record_count"] == 7
    assert len(body["preview"]) == 5
    assert body["preview"][0]["title"] == "体检条目1"
    assert body["elapsed_seconds"] == pytest.approx(0.42)
    assert body["artifact_paths"] == [str(snap)]
    assert body["error"] is None
    assert captured["site_id"] == "alpha_rank"
    assert captured["action"] == "top_board"
    assert Path(captured["data_dir"]) == tmp_path / "data"
    assert Path(captured["sites_dir"]) == tmp_path / "sites"
    # Production DB directory gained zero new files (run_site_test uses isolated temp stores).
    assert {p.name for p in (tmp_path / "data").iterdir()} == before_files


def test_site_test_endpoint_failure_and_no_body(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_fail(site_id: str, action: str | None = None, **kwargs: Any) -> SiteTestReport:
        return SiteTestReport(
            site_id=site_id,
            action=action or "fetch_page",
            worker_type="watch",
            proxy_mode="inherit",
            ok=False,
            status="dead_letter",
            elapsed_seconds=1.23,
            records=[],
            artifact_paths=[],
            error="TimeoutError: read timed out",
        )

    monkeypatch.setattr(service, "run_site_test", fake_fail)
    resp = client.post("/api/sites/beta_feed/test")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False and body["record_count"] == 0
    assert body["error"] == "TimeoutError: read timed out"


def test_records_filter_search_and_readonly_side_effect_free(client: TestClient, env: dict[str, Path]) -> None:
    data_dir = env["data_dir"]
    before_names = sorted(p.name for p in data_dir.iterdir())
    assert not any(n.endswith(("-wal", "-shm")) for n in before_names)

    all_res = client.get("/api/records").json()
    assert all_res["count"] == 3
    assert all_res["sites"] == ["alpha_rank", "beta_feed"]
    assert all_res["boards"] == ["hot", "new"]
    expected_keys = {
        "site_id", "entity_key", "board", "rank", "title", "url",
        "metric_name", "metric_value", "summary", "tags", "extracted_at",
    }
    assert expected_keys <= set(all_res["records"][0])
    assert all_res["records"][0]["entity_key"] == "doc-9"  # newest extracted_at first

    by_site = client.get("/api/records", params={"site_id": "alpha_rank"}).json()
    assert by_site["count"] == 2 and {r["site_id"] for r in by_site["records"]} == {"alpha_rank"}
    assert by_site["sites"] == ["alpha_rank", "beta_feed"]  # full option list preserved

    by_board = client.get("/api/records", params={"board": "new"}).json()
    assert by_board["count"] == 1 and by_board["records"][0]["board"] == "new"

    by_q = client.get("/api/records", params={"q": "异步"}).json()
    assert by_q["count"] == 0
    by_q2 = client.get("/api/records", params={"q": "热点"}).json()
    assert by_q2["count"] == 1 and by_q2["records"][0]["entity_key"] == "item-1"
    by_q3 = client.get("/api/records", params={"q": "async"}).json()
    assert by_q3["count"] == 1 and by_q3["records"][0]["site_id"] == "beta_feed"

    limited = client.get("/api/records", params={"limit": 1}).json()
    assert limited["count"] == 1 and len(limited["records"]) == 1

    # query_only must never create or leave -wal/-shm files or new files.
    after_names = sorted(p.name for p in data_dir.iterdir())
    assert after_names == before_names


def test_records_missing_db_does_not_create_files(tmp_path: Path) -> None:
    data_dir = tmp_path / "empty_data"
    data_dir.mkdir()
    app = create_app(data_dir=data_dir, sites_dir=tmp_path)
    c = _client(app)
    body = c.get("/api/records").json()
    assert body["records"] == [] and body["sites"] == [] and body["boards"] == []
    assert list(data_dir.iterdir()) == []


def test_tasks_endpoint_filter_and_limit(client: TestClient) -> None:
    res = client.get("/api/tasks").json()
    assert res["count"] == 3
    assert res["tasks"][0]["status"] == "succeeded"  # latest updated_at
    assert {"site_id", "action", "status", "updated_at", "last_error"} <= set(res["tasks"][0])

    retry = client.get("/api/tasks", params={"status": "retry_wait"}).json()
    assert retry["count"] == 1
    assert retry["tasks"][0]["status"] == "retry_wait"
    assert "503" in retry["tasks"][0]["last_error"]

    dead = client.get("/api/tasks", params={"status": "dead_letter", "limit": 1}).json()
    assert dead["count"] == 1 and dead["tasks"][0]["status"] == "dead_letter"


def test_actions_gc_dry_run_and_default(client: TestClient, env: dict[str, Path]) -> None:
    art_dir = env["data_dir"] / "artifacts" / "alpha_rank" / "2026-11-01"
    art_dir.mkdir(parents=True)
    old_snap = art_dir / "old.html"
    old_snap.write_text("old snapshot", encoding="utf-8")
    old_ts = (datetime.now(UTC) - timedelta(days=40)).timestamp()
    os.utime(old_snap, (old_ts, old_ts))

    dry = client.post("/api/actions/gc", json={"dry_run": True})
    assert dry.status_code == 200
    body = dry.json()
    assert body["ok"] is True and body["dry_run"] is True
    assert body["files_deleted"] >= 1
    assert old_snap.is_file(), "dry-run GC must not delete files"

    # Default body omitted (and explicit null) MUST stay preview-only (dry_run=True).
    default = client.post("/api/actions/gc")
    assert default.status_code == 200
    assert default.json()["ok"] is True and default.json()["dry_run"] is True
    assert old_snap.is_file()

    real = client.post("/api/actions/gc", json={"dry_run": False})
    assert real.status_code == 200
    assert real.json()["ok"] is True and real.json()["dry_run"] is False
    assert not old_snap.exists()


def test_actions_archive_dry_run_and_missing_lake(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyarrow")
    dry = client.post("/api/actions/archive", json={"dry_run": True})
    assert dry.status_code == 200
    body = dry.json()
    assert body["ok"] is True and body["dry_run"] is True
    assert "归档" in body["message"]

    # Omitted body defaults to dry_run=True (never destructive by accident).
    default = client.post("/api/actions/archive")
    assert default.status_code == 200 and default.json()["dry_run"] is True

    # Simulate missing pyarrow ([lake] extra absent) -> clear install hint, no crash.
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    missing = client.post("/api/actions/archive", json={"dry_run": True})
    assert missing.status_code == 200
    mbody = missing.json()
    assert mbody["ok"] is False
    assert 'python -m pip install -e ".[lake]"' in mbody["message"]


def test_actions_collect_runs_pipeline_and_blocks_reentry(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, int]] = []

    def fake_pool(worker_type: str, data_dir: Path, sites_dir: Path, **kwargs: Any) -> PoolStats:
        calls.append((worker_type, kwargs.get("concurrency", 1)))
        return PoolStats(processed=5, succeeded=5, failed=0)

    monkeypatch.setattr(service, "run_worker_pool", fake_pool)
    first = client.post("/api/actions/collect")
    assert first.status_code == 200
    body = first.json()
    assert body["ok"] is True and body["started"] is True and body["running"] is False
    assert calls == [("watch", 4)]
    assert body["processed"] == 5 and body["succeeded"] == 5 and "enqueued" in body

    # Simulate an already-running collection by holding the non-blocking lock.
    assert service._COLLECT_LOCK.acquire(blocking=False)
    try:
        second = client.post("/api/actions/collect").json()
        assert second["started"] is False and second["running"] is True
        assert "正在执行中" in second["message"]
    finally:
        service._COLLECT_LOCK.release()
    assert calls == [("watch", 4)]  # no second worker pool launched


@pytest.mark.parametrize("missing_mod", ["uvicorn", "yggdrasil.ui.app"])
def test_cli_ui_missing_ui_dependency_friendly_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_mod: str
) -> None:
    monkeypatch.setitem(sys.modules, missing_mod, None)
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--data-dir", str(tmp_path / "data"), "ui", "--no-browser"])
    assert res.exit_code == 1
    assert 'python -m pip install -e ".[ui]"' in res.output
    assert "[ui]" in res.output


def test_cli_ui_lazy_start_options_and_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    class _FakeConfig:
        def __init__(self, app_obj: Any, **kwargs: Any) -> None:
            self.app = app_obj
            self.kwargs = kwargs

    class _FakeServer:
        def __init__(self, config: Any) -> None:
            self.config = config
            self.should_exit = False
            self.pid_seen: str | None = None

        def run(self) -> None:
            self.pid_seen = (self.config.app.state.data_dir / "ui.pid").read_text(
                encoding="utf-8"
            )
            captured["app"] = self.config.app
            captured["kwargs"] = self.config.kwargs
            captured["server"] = self
            captured["pid_seen"] = self.pid_seen

    fake_uvicorn = types.SimpleNamespace(Config=_FakeConfig, Server=_FakeServer)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    import yggdrasil.runtime.cli as cli_module

    monkeypatch.setattr(cli_module, "_ui_already_running", lambda _url: False)

    opened: list[str] = []
    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u) or True)

    class _ImmediateTimer:
        def __init__(self, _interval: float, fn: Any, args: tuple = ()) -> None:
            self._fn = fn
            self._args = args
            self.daemon = True

        def start(self) -> None:
            self._fn(*self._args)

    monkeypatch.setattr("threading.Timer", _ImmediateTimer)

    runner = CliRunner()
    data_dir = tmp_path / "cli_data"
    sites_dir = tmp_path / "sites"
    sites_dir.mkdir()
    res = runner.invoke(
        cli_app,
        [
            "--data-dir", str(data_dir),
            "--sites-dir", str(sites_dir),
            "ui",
            "--port", "8899",
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured["kwargs"]["host"] == "127.0.0.1"
    assert captured["kwargs"]["port"] == 8899
    assert captured["app"].state.data_dir == data_dir.resolve()
    assert captured["app"].state.sites_dir == sites_dir.resolve()
    assert captured["app"].state.uvicorn_server is captured["server"]
    assert captured["pid_seen"] == str(os.getpid())
    assert not (data_dir / "ui.pid").exists(), "ui.pid must be cleaned up on exit"
    assert opened == ["http://127.0.0.1:8899"]

    # --no-browser suppresses webbrowser.open.
    opened.clear()
    res2 = runner.invoke(cli_app, ["--data-dir", str(data_dir), "ui", "--no-browser"])
    assert res2.exit_code == 0, res2.output
    assert captured["kwargs"]["port"] == 8765
    assert opened == []


def test_cli_ui_single_instance_guard_skips_second_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yggdrasil.runtime.cli as cli_module

    monkeypatch.setattr(cli_module, "_ui_already_running", lambda _url: True)
    fake_uvicorn = types.SimpleNamespace(
        Config=lambda *a, **k: pytest.fail("Config must not be built"),
        Server=lambda *a, **k: pytest.fail("Server must not be started"),
    )
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    opened: list[str] = []
    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u) or True)
    data_dir = tmp_path / "data"
    res = CliRunner().invoke(
        cli_app, ["--data-dir", str(data_dir), "ui", "--port", "8765"]
    )
    assert res.exit_code == 0, res.output
    assert "已在运行" in res.output
    assert opened == ["http://127.0.0.1:8765"]
    assert not (data_dir / "ui.pid").exists()


def test_windows_ui_scripts_have_bom_and_expected_content() -> None:
    scripts_dir = REPO_ROOT / "scripts"
    launch_raw = (scripts_dir / "launch_ui.ps1").read_bytes()
    shortcut_raw = (scripts_dir / "create_desktop_shortcut.ps1").read_bytes()
    assert launch_raw.startswith(b"\xef\xbb\xbf")
    assert shortcut_raw.startswith(b"\xef\xbb\xbf")

    launch = launch_raw.decode("utf-8-sig")
    for needle in ("Yggdrasil", "Find-YggdrasilPython", ".env", "YGG_HTTP_PROXY", "未配置代理", "yggdrasil", "ui", "$RepoRoot"):
        assert needle in launch
    assert "http://127.0.0.1:7897" not in launch

    shortcut = shortcut_raw.decode("utf-8-sig")
    for needle in ("WScript.Shell", "Yggdrasil 控制台.lnk", "launch_ui.ps1", "Remove", "ShouldProcess"):
        assert needle in shortcut


def test_health_endpoint(client: TestClient, env: dict[str, Path]) -> None:
    before = sorted(p.name for p in env["data_dir"].iterdir())
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok" and body["pid"] == os.getpid()
    assert sorted(p.name for p in env["data_dir"].iterdir()) == before


def test_settings_defaults_and_persistence(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app = create_app(data_dir=data_dir, sites_dir=tmp_path)
    c = _client(app)

    body = c.get("/api/settings").json()
    assert body["auto_collect_enabled"] is True
    assert body["check_interval_minutes"] == 30
    assert body["auto_maintenance_enabled"] is False  # safe default off (Patch v1.3.1)
    assert body["last_auto_run_at"] is None and body["last_auto_status"] == "idle"

    updated = c.post(
        "/api/settings",
        json={"auto_collect_enabled": False, "check_interval_minutes": 15},
    )
    assert updated.status_code == 200
    assert updated.json()["auto_collect_enabled"] is False
    assert updated.json()["check_interval_minutes"] == 15
    assert updated.json()["auto_maintenance_enabled"] is False

    raw_file = json.loads((data_dir / "ui_settings.json").read_text(encoding="utf-8"))
    assert raw_file["auto_collect_enabled"] is False
    assert raw_file["check_interval_minutes"] == 15

    # A brand-new app instance reads the persisted file.
    c2 = _client(create_app(data_dir=data_dir, sites_dir=tmp_path))
    assert c2.get("/api/settings").json()["auto_collect_enabled"] is False
    c3 = c2.post("/api/settings", json={"auto_maintenance_enabled": False}).json()
    assert c3["auto_maintenance_enabled"] is False
    assert c3["auto_collect_enabled"] is False

    # Validation rejects non-positive interval and unknown keys.
    assert c2.post("/api/settings", json={"check_interval_minutes": 0}).status_code == 422
    assert c2.post("/api/settings", json={"unknown_key": 1}).status_code == 422


def test_daemon_switch_control_and_daily_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app = create_app(data_dir=data_dir, sites_dir=tmp_path)
    c = _client(app)

    calls = {"collect": 0, "archive": 0, "gc": 0}

    def fake_collect(_data: Path, _sites: Path) -> dict[str, Any]:
        calls["collect"] += 1
        return {"ok": True, "started": True, "message": "采集完成"}

    def fake_archive(_data: Path, *, dry_run: bool = False) -> dict[str, Any]:
        assert dry_run is False
        calls["archive"] += 1
        return {"ok": True, "message": "归档完成"}

    def fake_gc(_data: Path, *, dry_run: bool = False) -> dict[str, Any]:
        assert dry_run is False
        calls["gc"] += 1
        return {"ok": True, "message": "清理完成"}

    monkeypatch.setattr(service, "run_collect_once", fake_collect)
    monkeypatch.setattr(service, "run_archive", fake_archive)
    monkeypatch.setattr(service, "run_gc", fake_gc)

    # Auto-maintenance is opt-in now: default fresh settings skip archive/gc.
    daemon = app.state.auto_daemon
    default_tick = daemon.run_check_once(now=T0)
    assert default_tick["ran_maintenance"] is False
    assert calls == {"collect": 1, "archive": 0, "gc": 0}

    # User explicitly opts in -> daily maintenance enabled and respected.
    enabled = c.post("/api/settings", json={"auto_maintenance_enabled": True})
    assert enabled.json()["auto_maintenance_enabled"] is True
    # Day 1 first tick after opt-in: collect + daily archive/gc once.
    first = daemon.run_check_once(now=T0)
    assert first["ran_collect"] is True and first["ran_maintenance"] is True
    assert calls == {"collect": 2, "archive": 1, "gc": 1}
    s1 = c.get("/api/settings").json()
    assert s1["last_auto_run_at"] is not None and s1["last_auto_status"] == "ok"
    assert s1["last_maintenance_at"] is not None

    # Same-day subsequent interval: collect runs again, maintenance capped at once/day.
    second = daemon.run_check_once(now=T0 + timedelta(minutes=30))
    assert second["ran_maintenance"] is False
    assert calls == {"collect": 3, "archive": 1, "gc": 1}

    # Turning auto_collect off via API prevents collection; maintenance still obeys its flag.
    c.post("/api/settings", json={"auto_collect_enabled": False})
    skipped = daemon.run_check_once(now=T0 + timedelta(minutes=60))
    assert skipped["status"] == "skipped"
    assert calls == {"collect": 3, "archive": 1, "gc": 1}

    # Next calendar day: daily maintenance runs again, collect stays off.
    next_day = daemon.run_check_once(now=T0 + timedelta(days=1))
    assert next_day["ran_collect"] is False and next_day["ran_maintenance"] is True
    assert calls == {"collect": 3, "archive": 2, "gc": 2}

    # Turning auto_maintenance off too suppresses all background work.
    c.post("/api/settings", json={"auto_maintenance_enabled": False})
    none_ran = daemon.run_check_once(now=T0 + timedelta(days=2))
    assert none_ran["status"] == "skipped"
    assert calls == {"collect": 3, "archive": 2, "gc": 2}


def test_daemon_lifespan_and_thread_wakeup_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    triggered = threading.Event()
    collect_calls: list[int] = []

    def fake_collect(_d: Path, _s: Path) -> dict[str, Any]:
        collect_calls.append(1)
        triggered.set()
        return {"ok": True, "message": "ok"}

    monkeypatch.setattr(service, "run_collect_once", fake_collect)
    monkeypatch.setattr(
        service,
        "run_archive",
        lambda *a, **k: pytest.fail("maintenance disabled in this test"),
    )

    app = create_app(data_dir=data_dir, sites_dir=tmp_path)
    daemon = app.state.auto_daemon
    with _client(app) as c:
        assert daemon.is_running() is True
        assert c.get("/api/health").status_code == 200
    assert not daemon.is_running(), "lifespan shutdown must stop the daemon thread"

    # Also verify a short initial delay actually triggers mocked collection without network.
    from yggdrasil.ui.automation import UISettingsPatch, save_settings_patch

    save_settings_patch(data_dir, UISettingsPatch(auto_maintenance_enabled=False))
    fast_daemon = AutoCollectDaemon(data_dir, tmp_path, initial_delay_seconds=0.05)
    fast_daemon.start()
    try:
        assert triggered.wait(timeout=3.0) is True
    finally:
        fast_daemon.stop()
    assert not fast_daemon.is_running() and collect_calls


def test_shutdown_endpoint_triggers_graceful_server_exit(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    called: list[bool] = []
    app = create_app(data_dir=data_dir, sites_dir=tmp_path, shutdown_callback=lambda: called.append(True))
    fake_server = types.SimpleNamespace(should_exit=False)
    app.state.uvicorn_server = fake_server
    c = _client(app)
    resp = c.post("/api/system/shutdown")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["status"] == "shutting_down"
    assert body["pid"] == os.getpid() and "message" in body
    assert fake_server.should_exit is True
    assert called == [True]


def test_windows_double_click_scripts_content_and_shortcut(tmp_path: Path) -> None:
    scripts_dir = REPO_ROOT / "scripts"
    start_bat = (scripts_dir / "start_ygg.bat").read_bytes()
    stop_bat = (scripts_dir / "stop_ygg.bat").read_bytes()
    toggle_bat = (scripts_dir / "toggle_autostart.bat").read_bytes()
    for raw in (start_bat, stop_bat, toggle_bat):
        raw.decode("ascii")  # pure-ASCII body avoids chcp 65001 multi-byte offset bugs
        assert b"chcp 65001 >nul" in raw
        assert b"ui_background.ps1" in raw
    assert b"/api/health" in start_bat and b"pythonw.exe -m yggdrasil ui --no-browser" in start_bat
    assert b"/api/system/shutdown" in stop_bat and b"ui.pid" in stop_bat
    assert b"pythonw.exe -m yggdrasil ui --no-browser" in toggle_bat

    ps1_raw = (scripts_dir / "ui_background.ps1").read_bytes()
    assert ps1_raw.startswith(b"\xef\xbb\xbf")
    ps1_text = ps1_raw.decode("utf-8-sig")
    for needle in (
        "pythonw.exe",
        "-WindowStyle Hidden",
        "ui.log",
        "ui.pid",
        "Yggdrasil 后台自启.lnk",
        "Start Menu",
        "Startup",
        "pythonw.exe -m yggdrasil ui --no-browser",
        "当前开机自启状态",
    ):
        assert needle in ps1_text

    if sys.platform != "win32":
        return
    # Isolated Startup folder in tmp_path: verify real COM .lnk create -> inspect -> remove.
    startup_dir = tmp_path / "Startup"
    base_cmd = [
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(scripts_dir / "ui_background.ps1"),
        "-Action", "toggle-autostart",
        "-StartupDir", str(startup_dir),
        "-RepoRoot", str(tmp_path),
    ]
    r1 = subprocess.run(base_cmd, capture_output=True, timeout=30, check=False)
    assert r1.returncode == 0, (r1.stdout + r1.stderr).decode("utf-8", errors="replace")
    lnk = startup_dir / "Yggdrasil 后台自启.lnk"
    assert lnk.is_file()

    inspect_cmd = (
        f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}'); "
        "Write-Output ($s.TargetPath + '|' + $s.Arguments + '|' + $s.WorkingDirectory)"
    )
    info = subprocess.run(
        ["powershell", "-NoProfile", "-Command", inspect_cmd],
        capture_output=True, timeout=30, check=True,
    ).stdout.decode("ascii", errors="ignore").strip()
    target, args, workdir = info.split("|")
    assert Path(target).name.lower() == "pythonw.exe"
    assert target.lower().endswith("pythonw.exe") and Path(target).is_file()
    assert args == "-m yggdrasil ui --no-browser"
    assert Path(workdir) == tmp_path

    r2 = subprocess.run(base_cmd, capture_output=True, timeout=30, check=False)
    assert r2.returncode == 0 and not lnk.exists()


def test_auto_maintenance_persisted_true_is_respected_and_index_unchecked(
    tmp_path: Path,
) -> None:
    from yggdrasil.ui.automation import UISettingsPatch, load_settings_file, save_settings_patch

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # Simulate an existing user whose ui_settings.json already enabled maintenance.
    (data_dir / "ui_settings.json").write_text(
        json.dumps({"auto_collect_enabled": False, "auto_maintenance_enabled": True}),
        encoding="utf-8",
    )
    app = create_app(data_dir=data_dir, sites_dir=tmp_path)
    c = _client(app)
    body = c.get("/api/settings").json()
    assert body["auto_maintenance_enabled"] is True
    assert body["auto_collect_enabled"] is False
    # Unrelated settings patch must NOT clobber the user's manual opt-in.
    save_settings_patch(data_dir, UISettingsPatch(check_interval_minutes=45))
    assert load_settings_file(data_dir).auto_maintenance_enabled is True

    html = Path("src/yggdrasil/ui/static/index.html").read_text(encoding="utf-8")
    assert 'id="chk-auto-maint" checked' not in html and 'id="chk-auto-maint" />' in html


def test_maintenance_endpoints_return_409_on_lock_and_daemon_skips(
    env: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from yggdrasil.storage.lock import maintenance_lock

    data_dir = env["data_dir"]
    app = create_app(data_dir=data_dir, sites_dir=env["sites_dir"])
    c = _client(app)
    daemon = app.state.auto_daemon

    with maintenance_lock(data_dir):
        # Read-only dry-run maintenance still succeeds without the lock.
        assert c.post("/api/actions/gc", json={"dry_run": True}).status_code == 200
        assert c.post("/api/actions/archive", json={"dry_run": True}).status_code == 200

        # Real (non-dry-run) maintenance collides -> HTTP 409 with friendly Chinese detail.
        r_gc = c.post("/api/actions/gc", json={"dry_run": False})
        assert r_gc.status_code == 409
        assert "数据目录正有其他存储维护任务在运行，请稍后再试" in r_gc.json()["detail"]
        r_ar = c.post("/api/actions/archive", json={"dry_run": False})
        assert r_ar.status_code == 409
        assert "数据目录正有其他存储维护任务在运行，请稍后再试" in r_ar.json()["detail"]

        # Background daemon with maintenance explicitly enabled logs and skips cleanly.
        c.post("/api/settings", json={"auto_collect_enabled": False, "auto_maintenance_enabled": True})
        with caplog.at_level(logging.WARNING, logger="yggdrasil.ui.automation"):
            res = daemon.run_check_once(now=T0)
        assert res["ran_maintenance"] is False and "跳过" in res["message"]
        assert daemon.status_dict()["last_maintenance_at"] is None
        assert daemon.status_dict()["last_auto_status"] == "ok"
        assert any("撞锁跳过" in rec.getMessage() for rec in caplog.records)

    # Once the lock is released, real GC succeeds again.
    after = c.post("/api/actions/gc", json={"dry_run": False})
    assert after.status_code == 200 and after.json()["ok"] is True


def test_sites_pool_archetype_and_test_target_filter(tmp_path: Path) -> None:
    sites_dir = tmp_path / "sites"
    sites_dir.mkdir()
    _write_site(
        sites_dir, "rank_site", pool="daily_ranks", archetype="snapshot", rpm=10
    )
    _write_site(
        sites_dir,
        "doc_site",
        mode="full",
        entry_action="crawl",
        pool="corpus",
        archetype="document",
        rpm=12,
    )
    _write_site(
        sites_dir,
        "target_demo",
        pool="test_targets",
        archetype="snapshot",
        rpm=5,
    )
    app = create_app(data_dir=tmp_path / "data", sites_dir=sites_dir)
    c = _client(app)

    default_sites = c.get("/api/sites").json()
    assert {s["site_id"] for s in default_sites} == {"rank_site", "doc_site"}
    doc = next(s for s in default_sites if s["site_id"] == "doc_site")
    assert doc["pool"] == "corpus"
    assert doc["archetype"] == "document"
    rank = next(s for s in default_sites if s["site_id"] == "rank_site")
    assert rank["pool"] == "daily_ranks" and rank["archetype"] == "snapshot"

    all_sites = c.get("/api/sites", params={"include_test_targets": "true"}).json()
    assert {s["site_id"] for s in all_sites} == {"rank_site", "doc_site", "target_demo"}
    target = next(s for s in all_sites if s["site_id"] == "target_demo")
    assert target["pool"] == "test_targets"

    # Overview keeps all sites (so health/pool pills can aggregate every pool).
    overview = c.get("/api/overview").json()
    assert {s["site_id"] for s in overview["sites"]} == {
        "rank_site",
        "doc_site",
        "target_demo",
    }


def test_records_pool_archetype_filters_snapshot_order_and_detail(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    batch = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    store = RecordStore(data_dir / "records.db")
    try:
        for rid, rank in (("s3", 3), ("s1", 1), ("s2", 2), ("sn", None)):
            payload: dict[str, Any] = {"board": "hot", "title": f"Rank {rid}"}
            if rank is not None:
                payload["rank"] = rank
            store.save(
                Record(
                    record_id=rid,
                    site_id="rank_site",
                    task_id="t1",
                    schema_id="ranking.item",
                    schema_version="1.0",
                    entity_key=f"e-{rid}",
                    content_hash="a" * 64,
                    data=payload,
                    extracted_at=batch,
                ),
                pool="daily_ranks",
                archetype="snapshot",
            )
        store.save(
            Record(
                record_id="old1",
                site_id="rank_site",
                task_id="t0",
                schema_id="ranking.item",
                schema_version="1.0",
                entity_key="e-old",
                content_hash="b" * 64,
                data={"board": "hot", "rank": 1, "title": "Old batch"},
                extracted_at=batch - timedelta(hours=1),
            ),
            pool="daily_ranks",
            archetype="snapshot",
        )
        store.save(
            Record(
                record_id="d1",
                site_id="doc_site",
                task_id="t2",
                schema_id="article.item",
                schema_version="1.0",
                entity_key="doc-1",
                content_hash="c" * 64,
                data={
                    "title": "长文一",
                    "url": "https://example.org/d1",
                    "domain_tag": "psychology",
                    "word_count": 1200,
                    "published_at": "2026-11-30",
                    "content_markdown": "# 标题\n\n正文内容",
                },
                extracted_at=batch + timedelta(minutes=1),
            ),
            pool="corpus",
            archetype="document",
        )
        store.save(
            Record(
                record_id="d2",
                site_id="doc_site",
                task_id="t3",
                schema_id="article.item",
                schema_version="1.0",
                entity_key="doc-2",
                content_hash="d" * 64,
                data={
                    "title": "长文二",
                    "domain_tag": "finance_econ",
                    "word_count": 800,
                    "content_markdown": "正文二",
                },
                extracted_at=batch + timedelta(minutes=2),
            ),
            pool="corpus",
            archetype="document",
        )
        store.save(
            Record(
                record_id="a1",
                site_id="asset_site",
                task_id="t4",
                schema_id="media.file",
                schema_version="1.0",
                entity_key="asset-1",
                content_hash="e" * 64,
                data={
                    "title": "PDF 原件",
                    "mime_type": "application/pdf",
                    "file_size": 2048,
                    "sha256": "abcdef012345" + "0" * 52,
                    "local_path": "media/ab/abcdef.pdf",
                    "extracted_text": "提取内容",
                },
                extracted_at=batch + timedelta(minutes=3),
            ),
            pool="default",
            archetype="asset",
        )
    finally:
        store.close()

    app = create_app(data_dir=data_dir, sites_dir=tmp_path / "sites")
    c = _client(app)

    snap = c.get(
        "/api/records",
        params={
            "pool": "daily_ranks",
            "archetype": "snapshot",
            "site_id": "rank_site",
            "board": "hot",
            "limit": 50,
        },
    ).json()
    assert snap["count"] == 5
    assert [r["rank"] for r in snap["records"][:4]] == [1, 2, 3, None]
    assert snap["records"][3]["entity_key"] == "e-sn"
    assert snap["records"][4]["record_id"] == "old1"  # older batch comes after

    docs = c.get("/api/records", params={"pool": "corpus"}).json()
    assert docs["count"] == 2
    assert {r["archetype"] for r in docs["records"]} == {"document"}
    assert docs["records"][0]["record_id"] == "d2"  # non-snapshot: newest first
    assert "corpus" in docs["pools"] and "document" in docs["archetypes"]
    assert "daily_ranks" in docs["pools"]

    by_arch = c.get(
        "/api/records", params={"archetype": "document", "site_id": "doc_site"}
    ).json()
    assert by_arch["count"] == 2

    assets = c.get("/api/records", params={"archetype": "asset"}).json()
    assert assets["count"] == 1
    asset = assets["records"][0]
    assert asset["mime_type"] == "application/pdf"
    assert asset["sha256_short"] == "abcdef012345"
    assert asset["local_path"] == "media/ab/abcdef.pdf"
    assert asset["has_extracted_text"] is True

    detail = c.get("/api/records/d1").json()
    assert detail["record_id"] == "d1"
    assert detail["pool"] == "corpus" and detail["archetype"] == "document"
    assert detail["content_markdown"] == "# 标题\n\n正文内容"
    assert detail["domain_tag"] == "psychology"
    assert c.get("/api/records/missing-record").status_code == 404


def test_site_run_endpoint_non_blocking_limit_and_duplicate_guard(
    client: TestClient, env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    release = threading.Event()
    captured: dict[str, Any] = {}

    def fake_pool(worker_type: str, data_dir: Path, sites_dir: Path, **kwargs: Any) -> PoolStats:
        captured.update(
            worker_type=worker_type,
            data_dir=Path(data_dir),
            sites_dir=Path(sites_dir),
            **kwargs,
        )
        started.set()
        assert release.wait(5.0)
        return PoolStats(processed=1, succeeded=1, failed=0)

    monkeypatch.setattr(service, "run_worker_pool", fake_pool)
    service._SITE_RUNS.clear()
    try:
        t0 = time.perf_counter()
        resp = client.post(
            "/api/sites/alpha_rank/run",
            json={"action": "top_board", "limit": 7},
        )
        elapsed = time.perf_counter() - t0
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True and body["started"] is True and body["running"] is True
        assert body["action"] == "top_board" and body["limit"] == 7
        assert body["params"]["limit"] == 7
        assert elapsed < 1.0, "single-site run must not block the HTTP request"

        assert started.wait(timeout=3.0)
        dup = client.post(
            "/api/sites/alpha_rank/run",
            json={"action": "top_board", "limit": 7},
        ).json()
        assert dup["started"] is False and dup["running"] is True
        assert "正在运行" in dup["message"]

        assert captured["worker_type"] == "watch"
        assert captured["site_id"] == "alpha_rank"
        assert captured["concurrency"] == 1 and captured["max_tasks"] == 1000
        assert captured["data_dir"] == env["data_dir"]

        store = TaskStore(env["data_dir"] / "tasks.db")
        try:
            tasks = [t for t in store.list_tasks(limit=100) if t.action == "top_board"]
        finally:
            store.close()
        assert tasks and tasks[-1].site_id == "alpha_rank"
        assert tasks[-1].params.get("limit") == 7

        release.set()
        deadline = time.time() + 3.0
        state: dict[str, Any] | None = None
        while time.time() < deadline:
            runs = client.get("/api/sites/runs").json()["runs"]
            state = runs.get("alpha_rank")
            if state and not state["running"]:
                break
            time.sleep(0.02)
        assert state is not None and state["running"] is False
        assert state["status"] == "ok" and state["processed"] == 1

        # Out-of-range limit is rejected before launching any background work.
        bad = client.post("/api/sites/alpha_rank/run", json={"limit": 999}).json()
        assert bad["ok"] is False and bad["started"] is False
    finally:
        release.set()
        service._SITE_RUNS.clear()


def test_queue_preview_and_purge_dry_run_protection(
    client: TestClient, env: dict[str, Path]
) -> None:
    store = TaskStore(env["data_dir"] / "tasks.db")
    try:
        now = T0 + timedelta(hours=2)
        store.enqueue(_make_task("alpha_rank", "poll", "p1", now), now=now)
        store.enqueue(_make_task("alpha_rank", "poll", "p2", now), now=now)
        store.enqueue(
            _make_task("beta_feed", "fetch_page", "p3", now, worker_type="watch"),
            now=now,
        )
    finally:
        store.close()

    queue = client.get("/api/tasks/queue").json()
    assert queue["total"] == 3
    by_key = {
        (g["site_id"], g["worker_type"], g["action"]): g["count"]
        for g in queue["groups"]
    }
    assert by_key[("alpha_rank", "watch", "poll")] == 2
    assert by_key[("beta_feed", "watch", "fetch_page")] == 1

    # Default (omitted dry_run / omitted body) must be preview-only and delete nothing.
    preview_default = client.post("/api/tasks/purge", json={}).json()
    assert preview_default["dry_run"] is True
    assert preview_default["total"] == 3 and preview_default["deleted"] == 0
    preview_no_body = client.post("/api/tasks/purge").json()
    assert preview_no_body["dry_run"] is True and preview_no_body["deleted"] == 0
    assert client.get("/api/tasks/queue").json()["total"] == 3

    preview = client.post(
        "/api/tasks/purge",
        json={
            "site_id": "alpha_rank",
            "worker_type": "watch",
            "action": "poll",
            "dry_run": True,
        },
    ).json()
    assert preview["dry_run"] is True
    assert preview["total"] == 2 and preview["deleted"] == 0
    assert client.get("/api/tasks/queue").json()["total"] == 3

    applied = client.post(
        "/api/tasks/purge",
        json={
            "site_id": "alpha_rank",
            "worker_type": "watch",
            "action": "poll",
            "dry_run": False,
        },
    ).json()
    assert applied["dry_run"] is False
    assert applied["deleted"] == 2
    after = client.get("/api/tasks/queue").json()
    assert after["total"] == 1
    assert after["groups"][0]["site_id"] == "beta_feed"

    # Non-pending rows (retry_wait / dead_letter / succeeded) are untouched.
    tasks = client.get("/api/tasks", params={"limit": 50}).json()
    assert tasks["count"] == 4


def test_ui_security_host_origin_content_type_and_csrf(
    env: dict[str, Path],
) -> None:
    app = create_app(data_dir=env["data_dir"], sites_dir=env["sites_dir"])
    raw = TestClient(app, base_url=LOCAL_BASE_URL)

    page = raw.get("/")
    assert page.status_code == 200
    assert "__YGG_CSRF_TOKEN__" not in page.text
    assert app.state.csrf_token in page.text
    assert "X-YGG-Token" in page.text

    # Host must be loopback (with or without port / IPv6 brackets).
    assert raw.get("/api/health", headers={"Host": "evil.example"}).status_code == 403
    assert raw.get("/api/health", headers={"Host": "127.0.0.1:8765"}).status_code == 200
    assert raw.get("/api/health", headers={"Host": "localhost:8765"}).status_code == 200
    assert raw.get("/api/health", headers={"Host": "[::1]:8765"}).status_code == 200

    token = app.state.csrf_token
    good = {
        "Content-Type": "application/json",
        "X-YGG-Token": token,
        "Origin": LOCAL_BASE_URL,
    }
    assert (
        raw.post(
            "/api/actions/gc",
            json={"dry_run": True},
            headers={**good, "Origin": "http://evil.example"},
        ).status_code
        == 403
    )
    assert (
        raw.post(
            "/api/actions/gc",
            json={"dry_run": True},
            headers={**good, "Referer": "http://evil.example/page"},
        ).status_code
        == 403
    )
    assert (
        raw.post(
            "/api/actions/gc",
            content=b'{"dry_run": true}',
            headers={"X-YGG-Token": token},
        ).status_code
        == 403
    )
    assert (
        raw.post(
            "/api/actions/gc",
            content=b'{"dry_run": true}',
            headers={"Content-Type": "text/plain", "X-YGG-Token": token},
        ).status_code
        == 403
    )
    assert (
        raw.post(
            "/api/actions/gc",
            json={"dry_run": True},
            headers={"Content-Type": "application/json"},
        ).status_code
        == 403
    )
    assert (
        raw.post(
            "/api/actions/gc",
            json={"dry_run": True},
            headers={"Content-Type": "application/json", "X-YGG-Token": "wrong"},
        ).status_code
        == 403
    )
    accepted = raw.post("/api/actions/gc", json={"dry_run": True}, headers=good)
    assert accepted.status_code == 200 and accepted.json()["dry_run"] is True


def test_ui_auth_token_required_when_configured(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path, sites_dir=tmp_path, auth_token="s3cret")
    raw = TestClient(app, base_url=LOCAL_BASE_URL)
    assert raw.get("/api/health").status_code == 401
    assert (
        raw.get("/api/health", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    assert (
        raw.get("/api/health", headers={"Authorization": "Bearer s3cret"}).status_code
        == 200
    )
    assert (
        raw.get("/api/health", headers={"Authorization": "Token s3cret"}).status_code
        == 200
    )
    headers = {
        "Authorization": "Bearer s3cret",
        "Content-Type": "application/json",
        "X-YGG-Token": app.state.csrf_token,
    }
    assert (
        raw.post("/api/tasks/purge", json={"dry_run": True}, headers=headers).status_code
        == 200
    )


def test_cli_ui_rejects_non_loopback_host_without_auth_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yggdrasil.runtime.cli as cli_module

    monkeypatch.delenv("YGG_UI_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli_module, "_load_ui_dotenv", lambda: None)
    data_dir = tmp_path / "data"
    res = CliRunner().invoke(
        cli_app,
        ["--data-dir", str(data_dir), "ui", "--host", "0.0.0.0", "--no-browser"],
    )
    assert res.exit_code == 1
    assert "安全风险" in res.output and "YGG_UI_AUTH_TOKEN" in res.output
    assert not data_dir.exists()


def test_cli_ui_allows_non_loopback_host_with_auth_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yggdrasil.runtime.cli as cli_module

    monkeypatch.setenv("YGG_UI_AUTH_TOKEN", "s3cret")
    monkeypatch.setattr(cli_module, "_load_ui_dotenv", lambda: None)
    monkeypatch.setattr(cli_module, "_ui_already_running", lambda _url: False)
    captured: dict[str, Any] = {}

    class _FakeConfig:
        def __init__(self, app_obj: Any, **kwargs: Any) -> None:
            self.app = app_obj
            self.kwargs = kwargs

    class _FakeServer:
        def __init__(self, config: Any) -> None:
            self.config = config
            self.should_exit = False

        def run(self) -> None:
            captured["app"] = self.config.app
            captured["kwargs"] = self.config.kwargs

    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        types.SimpleNamespace(Config=_FakeConfig, Server=_FakeServer),
    )
    res = CliRunner().invoke(
        cli_app,
        [
            "--data-dir", str(tmp_path / "data"),
            "ui",
            "--host", "0.0.0.0",
            "--no-browser",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "警告" in res.output
    assert captured["app"].state.auth_token == "s3cret"


def test_readonly_services_never_create_sqlite_files(tmp_path: Path) -> None:
    from yggdrasil.storage.gc import run_storage_gc
    from yggdrasil.storage.policy import StoragePolicy

    empty = tmp_path / "empty"
    empty.mkdir()
    purge = service.purge_pending_tasks(empty, dry_run=True)
    assert purge["total"] == 0 and purge["deleted"] == 0
    assert service.query_records(empty)["count"] == 0
    assert service.query_tasks(empty)["count"] == 0
    overview = service.overview(empty, tmp_path / "sites")
    assert all(count == 0 for count in overview["task_counts"].values())
    assert overview["task_counts"]["pending"] == 0
    gc_report = run_storage_gc(empty, StoragePolicy(), dry_run=True)
    assert gc_report.files_deleted == 0 and gc_report.rows_deleted == 0
    assert list(empty.iterdir()) == []

    missing = tmp_path / "never_created"
    assert service.purge_pending_tasks(missing, dry_run=True)["total"] == 0
    assert not missing.exists()


def test_records_search_escapes_like_wildcards(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = RecordStore(data_dir / "records.db")
    titles = {
        "lit": "A_%_B",
        "plain": "AxxB",
        "pct": "100% done",
        "under": "foo_bar",
        "slash": r"path\to",
    }
    try:
        for rid, title in titles.items():
            store.save(
                Record(
                    record_id=rid,
                    site_id="demo",
                    task_id="t",
                    schema_id="demo.item",
                    schema_version="1.0",
                    entity_key=rid,
                    content_hash="a" * 64,
                    data={"title": title},
                    extracted_at=T0,
                )
            )
    finally:
        store.close()

    app = create_app(data_dir=data_dir, sites_dir=tmp_path / "sites")
    c = _client(app)
    literal = c.get("/api/records", params={"q": "_%"}).json()
    assert literal["count"] == 1
    assert literal["records"][0]["title"] == "A_%_B"

    underscore = c.get("/api/records", params={"q": "_"}).json()
    assert {r["title"] for r in underscore["records"]} == {"A_%_B", "foo_bar"}

    backslash = c.get("/api/records", params={"q": "\\"}).json()
    assert backslash["count"] == 1 and backslash["records"][0]["title"] == r"path\to"


def test_overview_sql_group_by_aggregates_full_dataset(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    store = TaskStore(data_dir / "tasks.db")
    store.close()
    conn = sqlite3.connect(str(data_dir / "tasks.db"))
    try:
        base = "2026-12-01T12:00:00+00:00"
        late = "2026-12-01T13:00:00+00:00"
        rows = [
            (
                f"ok-{i}", "bulk_site", "watch", "poll", None, "{}", f"ok-{i}",
                10, "succeeded", 1, 3, None, None, base, None, None, base, base,
            )
            for i in range(20000)
        ]
        rows.extend(
            (
                f"dead-{i}", "bulk_site", "watch", "poll", None, "{}", f"dead-{i}",
                10, "dead_letter", 1, 3, None, None, late, None, "err", late, late,
            )
            for i in range(50)
        )
        conn.executemany(
            "INSERT INTO tasks (task_id, site_id, worker_type, action, target_url, "
            "params, idempotency_key, priority, status, attempt, max_attempts, "
            "lease_owner, lease_expires_at, next_run_at, parent_task_id, last_error, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    sites_dir = tmp_path / "sites"
    _write_site(sites_dir, "bulk_site", proxy_mode="direct")
    app = create_app(data_dir=data_dir, sites_dir=sites_dir)
    c = _client(app)
    body = c.get("/api/overview").json()
    health = next(s["health"] for s in body["sites"] if s["site_id"] == "bulk_site")
    assert health["tasks"] == 20050
    assert health["succeeded"] == 20000
    assert health["failed"] == 50
    assert health["active"] == 0
    assert health["last_status"] == "dead_letter"
    assert body["task_counts"]["succeeded"] == 20000
    assert body["task_counts"]["dead_letter"] == 50
