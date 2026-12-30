"""Offline tests for the Learning Scientists long-form corpus plugin."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.capabilities.markdown import count_words
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_manifest, load_plugin
from yggdrasil.runtime.workers.graph import GraphWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore
from yggdrasil.testing import FakeHTTPTransport, make_test_context

SITES_ROOT = Path(__file__).resolve().parents[2]
SITE_ID = "learning_scientists"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SITEMAP_URL = "https://www.learningscientists.org/sitemap.xml"
ARTICLE_URL = "https://www.learningscientists.org/blog/2026/11/26"
FIXED_NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def _task(
    *,
    action: str = "crawl",
    url: str | None = None,
    params: dict | None = None,
    key: str = "learning_scientists:graph:crawl:",
) -> Task:
    return Task(
        task_id=uuid.uuid4().hex,
        site_id=SITE_ID,
        worker_type="graph",
        action=action,
        target_url=url,
        params=params or {},
        idempotency_key=key,
        priority=50,
        next_run_at=FIXED_NOW,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )


def _connector():
    return load_plugin(SITES_ROOT, SITE_ID)["connector"]


def _sitemap_bytes() -> bytes:
    return (FIXTURES / "sitemap_sample.xml").read_bytes()


def _article_bytes(name: str = "article_main.html") -> bytes:
    return (FIXTURES / name).read_bytes()


def test_manifest_contract() -> None:
    manifest = load_manifest(SITES_ROOT, SITE_ID)
    assert manifest.site_id == SITE_ID
    assert manifest.mode == "full"
    assert manifest.proxy_mode == "inherit"
    assert manifest.schedules == []
    assert manifest.rate_limit.requests_per_minute == 12
    assert "http" in manifest.capabilities
    assert manifest.export.entry_action == "crawl"
    assert manifest.export.entry_worker == "graph"


def test_sitemap_discovery_filters_non_articles_and_dedupes() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://www.learningscientists.org/blog</loc></url>
      <url><loc>https://www.learningscientists.org/blog/tag/sleep</loc></url>
      <url><loc>https://www.learningscientists.org/blog/category/Digests</loc></url>
      <url><loc>https://www.learningscientists.org/about</loc></url>
      <url><loc>https://www.learningscientists.org/blog/2026/11/26?utm_source=x</loc></url>
      <url><loc>https://www.learningscientists.org/blog/2026/11/26</loc></url>
      <url><loc>https://www.learningscientists.org/blog/2026/11/26/#comments</loc></url>
      <url><loc>https://www.learningscientists.org/blog/12-11</loc></url>
    </urlset>"""
    fake = FakeHTTPTransport()
    fake.add(SITEMAP_URL, xml, content_type="application/xml")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(params={"limit": 5}), ctx)
    fetches = [spec for spec in result.next_tasks if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetches] == [
        "https://www.learningscientists.org/blog/2026/11/26",
        "https://www.learningscientists.org/blog/12-11",
    ]
    assert [spec.action for spec in result.next_tasks] == ["fetch_article", "fetch_article"]


def test_crawl_limit_batches_and_continuation_cursor() -> None:
    connector = _connector()

    def run_crawl(params: dict) -> list:
        fake = FakeHTTPTransport()
        fake.add(SITEMAP_URL, _sitemap_bytes(), content_type="application/xml")
        ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
        return connector.run(_task(params=params), ctx).next_tasks

    all_specs = run_crawl({"limit": 100})
    all_urls = [spec.target_url for spec in all_specs if spec.action == "fetch_article"]
    assert len(all_urls) == 8
    assert not any(spec.action == "crawl" for spec in all_specs)

    # Quota filled by new articles in this page: must NOT derive a next crawl page.
    first = run_crawl({"limit": 3})
    fetch_first = [spec for spec in first if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_first] == all_urls[:3]
    assert not any(spec.action == "crawl" for spec in first)

    defaulted = run_crawl({})
    fetch_default = [spec for spec in defaulted if spec.action == "fetch_article"]
    assert len(fetch_default) == 5  # default payload.limit == 5
    assert not any(spec.action == "crawl" for spec in defaulted)

    # Skipping already anchored articles frees quota; next page carries remaining quota.
    existing = [
        f"learning_scientists:article:{all_urls[0]}",
        f"learning_scientists:article:{all_urls[1]}",
    ]
    skipped = run_crawl({"limit": 3, "existing_entity_keys": existing})
    fetch_skipped = [spec for spec in skipped if spec.action == "fetch_article"]
    cont_skipped = [spec for spec in skipped if spec.action == "crawl"]
    assert [spec.target_url for spec in fetch_skipped] == [all_urls[2]]
    assert len(cont_skipped) == 1
    assert cont_skipped[0].params == {"offset": 3, "limit": 2}

    next_page = run_crawl(
        {"offset": 3, "limit": 2, "existing_entity_keys": existing}
    )
    fetch_next = [spec for spec in next_page if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_next] == all_urls[3:5]
    assert not any(spec.action == "crawl" for spec in next_page)

    # Entire first page skipped: carry full limit to the next page.
    all_skipped = run_crawl({"limit": 2, "existing_entity_keys": existing})
    assert not any(spec.action == "fetch_article" for spec in all_skipped)
    cont_all = [spec for spec in all_skipped if spec.action == "crawl"]
    assert len(cont_all) == 1 and cont_all[0].params == {"offset": 2, "limit": 2}

    # Explicit offset still respects the page end and stops when quota is filled.
    last = run_crawl({"offset": 6, "limit": 3})
    fetch_last = [spec for spec in last if spec.action == "fetch_article"]
    assert len(fetch_last) == 2
    assert all(spec.action == "fetch_article" for spec in last)

    repeated = run_crawl({"limit": 3})
    assert [s.idempotency_key for s in repeated if s.action == "fetch_article"] == [
        s.idempotency_key for s in fetch_first
    ]


def test_fetch_article_contract_markdown_and_metadata() -> None:
    fake = FakeHTTPTransport()
    fake.add(ARTICLE_URL, _article_bytes(), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    target = f"{ARTICLE_URL}?utm_source=newsletter#top"
    result = _connector().run(_task(action="fetch_article", url=target), ctx)

    assert len(result.records) == 1
    record = result.records[0]
    data = record.data
    assert record.schema_id == "article.item"
    assert record.schema_version == "1.0"
    assert record.entity_key == f"learning_scientists:article:{ARTICLE_URL}"
    assert len(record.content_hash) == 64
    assert data["title"] == "This Thanksgiving, Be Thankful for Forgetting"
    assert data["url"] == ARTICLE_URL
    assert data["domain_tag"] == "learning_execution"
    assert data["author"] == "Megan Sumeracki"
    assert data["published_at"] == "2026-11-26"
    assert data["section_path"] == [
        "Learning Scientists Posts",
        "For Teachers",
        "For Students",
        "For Parents",
    ]
    assert data["lang"] == "en"
    markdown = data["content_markdown"]
    assert data["word_count"] == count_words(markdown)
    assert data["word_count"] > 500
    assert "extremely important part of remembering" in markdown
    assert "What to Do When You Return from Break?" in markdown
    lowered = markdown.lower()
    for noise in ("subscribe", "leave a comment", "share-buttons", "facebook", "twitter", "linkedin"):
        assert noise not in lowered
    assert fake.calls[0]["impersonate"] == "chrome"


def test_short_announcement_is_filtered() -> None:
    fake = FakeHTTPTransport()
    short_url = "https://www.learningscientists.org/blog/2026/12/15"
    fake.add(short_url, _article_bytes("article_short.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(action="fetch_article", url=short_url), ctx)
    assert result.records == []
    assert len(result.events) == 1
    assert "short" in result.events[0].message.lower()


def test_missing_content_container_is_skipped() -> None:
    fake = FakeHTTPTransport()
    url = "https://www.learningscientists.org/blog/2026/1/1/podcast"
    fake.add(url, "<html><body><nav>Menu</nav><p>Show notes only.</p></body></html>", content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(action="fetch_article", url=url), ctx)
    assert result.records == []
    assert len(result.events) == 1
    assert "container missing" in result.events[0].message


def _run_graph_worker(tmp_path: Path, fake: FakeHTTPTransport, task: Task) -> list[Task]:
    task_store = TaskStore(tmp_path / "tasks.db")
    record_store = RecordStore(tmp_path / "records.db")
    event_store = EventStore(tmp_path / "events.db")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    client = HTTPClient(
        requests_per_minute=1000,
        max_concurrency=1,
        proxy_mode="inherit",
        transport=fake,
        impersonate_transport=fake,
        sleeper=lambda _seconds: None,
    )
    try:
        task_store.enqueue(task, now=FIXED_NOW)
        worker = GraphWorker(
            task_store=task_store,
            artifact_store=artifact_store,
            record_store=record_store,
            event_store=event_store,
            sites_dir=SITES_ROOT,
            http_client=client,
            sleeper=lambda _seconds: None,
        )
        return worker.run_until_empty(max_tasks=1000, now=FIXED_NOW)
    finally:
        client.close()
        task_store.close()
        record_store.close()
        event_store.close()


def _record_count(tmp_path: Path) -> int:
    store = RecordStore(tmp_path / "records.db")
    try:
        return len(store.list_by_site(SITE_ID, limit=10**9))
    finally:
        store.close()


def test_incremental_resume_skips_already_fetched_articles(tmp_path: Path) -> None:
    connector = _connector()
    probe_fake = FakeHTTPTransport()
    probe_fake.add(SITEMAP_URL, _sitemap_bytes(), content_type="application/xml")
    probe_ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=probe_fake)
    discovered = connector.run(_task(params={"limit": 100}), probe_ctx).next_tasks
    article_urls = [spec.target_url for spec in discovered if spec.action == "fetch_article"]
    assert len(article_urls) == 8

    fake = FakeHTTPTransport()
    fake.add(SITEMAP_URL, _sitemap_bytes(), content_type="application/xml")
    for url in article_urls:
        fake.add(url, _article_bytes(), content_type="text/html")

    first_processed = _run_graph_worker(tmp_path, fake, _task(params={"limit": 4}))
    assert len(first_processed) == 5  # crawl + 4 articles (quota filled, no next page)
    assert _record_count(tmp_path) == 4
    article_calls_first = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_first == 4

    # Second run skips the 4 anchored articles, pages once with remaining quota, fetches next 4.
    fake.add(SITEMAP_URL, _sitemap_bytes(), content_type="application/xml")
    fake.add(SITEMAP_URL, _sitemap_bytes(), content_type="application/xml")
    rerun = _task(params={"limit": 4})
    second_processed = _run_graph_worker(tmp_path, fake, rerun)
    assert len(second_processed) == 6  # crawl + continuation crawl + 4 new articles
    assert _record_count(tmp_path) == 8
    article_calls_second = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_second == 8

    # Third run: all 8 anchored; old pages are skipped without any article HTTP request.
    fake.add(SITEMAP_URL, _sitemap_bytes(), content_type="application/xml")
    fake.add(SITEMAP_URL, _sitemap_bytes(), content_type="application/xml")
    rerun_all = _task(params={"limit": 4})
    third_processed = _run_graph_worker(tmp_path, fake, rerun_all)
    assert len(third_processed) == 2  # initial crawl + paged crawl, no fetch tasks
    assert _record_count(tmp_path) == 8
    article_calls_after = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_after == article_calls_second

    task_store = TaskStore(tmp_path / "tasks.db")
    try:
        for task in (rerun, rerun_all):
            stored = task_store.get_task(task.task_id)
            assert stored is not None and stored.status == "succeeded"
    finally:
        task_store.close()


def test_record_serialized_data_is_deterministic_json() -> None:
    fake = FakeHTTPTransport()
    fake.add(ARTICLE_URL, _article_bytes(), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    first = _connector().run(_task(action="fetch_article", url=ARTICLE_URL), ctx).records[0]
    json.dumps(first.data)
    assert first.record_id == uuid.uuid5(uuid.NAMESPACE_URL, first.entity_key).hex
