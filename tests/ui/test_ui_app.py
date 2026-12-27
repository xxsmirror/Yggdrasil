"""Offline tests for the optional local web console (`ygg ui` and FastAPI app).

Uses FastAPI ``TestClient`` + ``tmp_path`` isolated databases/directories only.
Never touches real ``.ygg_data`` or the real Windows desktop.
"""

from __future__ import annotations

import os
import re
import sys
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

REPO_ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _write_site(
    sites_dir: Path,
    site_id: str,
    *,
    proxy_mode: str = "inherit",
    mode: str = "full",
    schedules: list[dict[str, Any]] | None = None,
    entry_action: str = "poll",
    rpm: int = 20,
) -> None:
    d = sites_dir / site_id
    d.mkdir(parents=True, exist_ok=True)
    manifest = {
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
    return TestClient(app)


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
        "先看效果（只预览，不真的删除或改动）",
        "? 使用说明",
        "排队中",
        "重试中",
        "彻底失败",
        "体检",
        "最新榜单浏览器",
        "最近任务与报错",
    ):
        assert label in html, f"missing UI label: {label}"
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
    beta = next(s for s in sites if s["site_id"] == "beta_feed")
    assert beta["actions"] == ["fetch_page"]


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
    c = TestClient(app)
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

    real = client.post("/api/actions/gc")  # default body omitted -> dry_run False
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

    def fake_uvicorn_run(app_obj: Any, **kwargs: Any) -> None:
        captured["app"] = app_obj
        captured["kwargs"] = kwargs

    fake_uvicorn = types.SimpleNamespace(run=fake_uvicorn_run)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)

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
    assert opened == ["http://127.0.0.1:8899"]

    # --no-browser suppresses webbrowser.open.
    opened.clear()
    res2 = runner.invoke(cli_app, ["--data-dir", str(data_dir), "ui", "--no-browser"])
    assert res2.exit_code == 0, res2.output
    assert captured["kwargs"]["port"] == 8765
    assert opened == []


def test_windows_ui_scripts_have_bom_and_expected_content() -> None:
    scripts_dir = REPO_ROOT / "scripts"
    launch_raw = (scripts_dir / "launch_ui.ps1").read_bytes()
    shortcut_raw = (scripts_dir / "create_desktop_shortcut.ps1").read_bytes()
    assert launch_raw.startswith(b"\xef\xbb\xbf")
    assert shortcut_raw.startswith(b"\xef\xbb\xbf")

    launch = launch_raw.decode("utf-8-sig")
    for needle in ("Yggdrasil", "Find-YggdrasilPython", ".env", "http://127.0.0.1:7897", "yggdrasil", "ui", "$RepoRoot"):
        assert needle in launch

    shortcut = shortcut_raw.decode("utf-8-sig")
    for needle in ("WScript.Shell", "Yggdrasil 控制台.lnk", "launch_ui.ps1", "Remove", "ShouldProcess"):
        assert needle in shortcut
