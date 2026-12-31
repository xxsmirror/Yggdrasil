"""Ranking boards suppress implicit fetch_entity unless fetch_details=True."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_manifest
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_SITES = REPO_ROOT / "sites"
RANKING_SITES = (
    "bangumi_rank",
    "bilibili",
    "douban_rank",
    "github_trending",
    "hackernews_ranks",
    "steam",
    "weread",
)
NOW = datetime(2026, 1, 1, tzinfo=UTC)
URL = "https://example.test/rank"

_PARSER = '''from __future__ import annotations
import hashlib, json
from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

def parse(artifact, raw_bytes):
    data = {"title": raw_bytes.decode("utf-8", errors="replace")}
    return PluginResult(records=[Record(
        record_id="rec-" + hashlib.sha256(raw_bytes).hexdigest()[:16],
        site_id=artifact.site_id,
        task_id=artifact.task_id,
        artifact_id=artifact.artifact_id,
        schema_id="ranking.item",
        schema_version="1.0",
        entity_key="e1",
        content_hash=hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
        data=data,
        extracted_at=artifact.fetched_at,
    )])
'''

_CONNECTOR = '''from __future__ import annotations
import hashlib, json
from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

def run(task, ctx):
    resp = ctx.http.get(task.target_url or "")
    raw = resp.content
    data = {"title": raw.decode("utf-8", errors="replace")}
    return PluginResult(records=[Record(
        record_id="rec-" + hashlib.sha256(raw).hexdigest()[:16],
        site_id=task.site_id,
        task_id=task.task_id,
        artifact_id=None,
        schema_id="ranking.item",
        schema_version="1.0",
        entity_key="e1",
        content_hash=hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(),
        data=data,
        extracted_at=task.updated_at,
    )])
'''


def test_all_seven_ranking_manifests_declare_snapshot_daily_ranks_and_default_off() -> None:
    for site_id in RANKING_SITES:
        manifest = load_manifest(REAL_SITES, site_id)
        assert manifest.pool == "daily_ranks"
        assert manifest.archetype == "snapshot"
        assert manifest.fetch_details is False
        assert manifest.archetype_for("ranking.item") == "snapshot"


def test_ranking_watch_derives_zero_fetch_entity_by_default_and_opt_in(
    tmp_path: Path,
) -> None:
    sites_root = tmp_path / "sites"
    for site_id in RANKING_SITES:
        site_dir = sites_root / site_id
        site_dir.mkdir(parents=True)
        manifest_text = (REAL_SITES / site_id / "manifest.yaml").read_text(
            encoding="utf-8"
        )
        (site_dir / "manifest.yaml").write_text(manifest_text, encoding="utf-8")
        (site_dir / "parser.py").write_text(_PARSER, encoding="utf-8")
        (site_dir / "connector.py").write_text(_CONNECTOR, encoding="utf-8")

        state = {"body": b"v1"}
        client = HTTPClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, content=state["body"], headers={"Content-Type": "text/plain"}
                )
            ),
            sleeper=lambda _s: None,
            retry={"max_attempts": 1},
        )
        task_store = TaskStore(tmp_path / f"{site_id}_tasks.db")
        record_store = RecordStore(tmp_path / f"{site_id}_records.db")
        event_store = EventStore(tmp_path / f"{site_id}_events.db")
        artifact_store = ArtifactStore(tmp_path / f"{site_id}_artifacts")
        worker = WatchWorker(
            task_store=task_store,
            artifact_store=artifact_store,
            record_store=record_store,
            event_store=event_store,
            sites_dir=sites_root,
            http_client=client,
        )
        try:
            def run_round(idx: int, body: bytes, extra: dict | None = None) -> None:
                state["body"] = body
                ts = NOW + timedelta(minutes=idx)
                params = dict(extra or {})
                task_store.enqueue(
                    Task(
                        task_id=f"{site_id}-w{idx}",
                        site_id=site_id,
                        worker_type="watch",
                        action="poll",
                        target_url=URL,
                        params=params,
                        idempotency_key=f"{site_id}:w:{idx}",
                        priority=10,
                        next_run_at=ts,
                        created_at=ts,
                        updated_at=ts,
                    ),
                    now=ts,
                )
                assert worker.run_once(now=ts) is not None

            run_round(1, b"v1")
            rec = record_store.latest(site_id, "e1")
            assert rec is not None
            assert rec.pool == "daily_ranks" and rec.archetype == "snapshot"
            assert task_store.list_tasks(worker_type="graph") == []

            # Content changed: diff recorded, but no zombie fetch_entity task.
            run_round(2, b"v2")
            assert len(event_store.query(event_type="diff_detected", site_id=site_id)) == 2
            assert task_store.list_tasks(worker_type="graph") == []

            # Explicit task-level opt-in restores the original derivation.
            run_round(3, b"v3", extra={"fetch_details": True})
            graph_tasks = task_store.list_tasks(worker_type="graph")
            assert len(graph_tasks) == 1
            assert graph_tasks[0].action == "fetch_entity"
            assert graph_tasks[0].params["entity_key"] == "e1"
        finally:
            client.close()
            task_store.close()
            record_store.close()
            event_store.close()
