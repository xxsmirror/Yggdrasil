"""Offline tests for the Psyche long-form corpus plugin."""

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
SITE_ID = "psyche"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SITEMAP_URL = "https://assets.psyche.co/sitemaps/psyche/main.xml"
GUIDE_URL = "https://psyche.co/guides/how-to-manage-intrusive-thoughts-with-the-help-of-cbt"
IDEA_URL = "https://psyche.co/ideas/a-touch-of-absurdity-can-help-to-wrap-your-mind-around-reality"
FIXED_NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def _task(
    *,
    action: str = "crawl",
    url: str | None = None,
    params: dict | None = None,
    key: str = "psyche:graph:crawl:",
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


def _fixture(name: str) -> bytes:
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
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
            xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
      <url><loc>https://psyche.co/guides</loc></url>
      <url><loc>https://psyche.co/ideas</loc></url>
      <url><loc>https://psyche.co/videos/some-film</loc></url>
      <url><loc>https://psyche.co/notes-to-self/short-note</loc></url>
      <url><loc>https://psyche.co/about</loc></url>
      <url><loc>https://psyche.co/guides/how-to-do-a-thing?utm_source=x</loc></url>
      <url><loc>https://psyche.co/guides/how-to-do-a-thing#top</loc></url>
      <url><loc>https://psyche.co/ideas/an-essay</loc>
        <image:image><image:loc>https://psyche.co/guides/not-a-real-page.jpg</image:loc></image:image>
      </url>
    </urlset>"""
    fake = FakeHTTPTransport()
    fake.add(SITEMAP_URL, xml, content_type="application/xml")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(params={"limit": 5}), ctx)
    fetches = [spec for spec in result.next_tasks if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetches] == [
        "https://psyche.co/guides/how-to-do-a-thing",
        "https://psyche.co/ideas/an-essay",
    ]
    assert [spec.action for spec in result.next_tasks] == ["fetch_article", "fetch_article"]


def test_discovery_reads_real_sitemap_fixture() -> None:
    fake = FakeHTTPTransport()
    fake.add(SITEMAP_URL, _fixture("sitemap_sample.xml"), content_type="application/xml")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(params={"limit": 100}), ctx)
    fetches = [spec for spec in result.next_tasks if spec.action == "fetch_article"]
    urls = [spec.target_url for spec in fetches]
    assert len(urls) == 12
    assert len(set(urls)) == 12
    assert sum("/guides/" in url for url in urls) == 6
    assert sum("/ideas/" in url for url in urls) == 6
    assert not any("/videos/" in url for url in urls)
    assert fake.calls[0]["impersonate"] == "chrome"


def test_crawl_limit_batches_and_continuation_cursor() -> None:
    connector = _connector()

    def run_crawl(params: dict) -> list:
        fake = FakeHTTPTransport()
        fake.add(SITEMAP_URL, _fixture("sitemap_sample.xml"), content_type="application/xml")
        ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
        return connector.run(_task(params=params), ctx).next_tasks

    all_specs = run_crawl({"limit": 100})
    all_urls = [spec.target_url for spec in all_specs if spec.action == "fetch_article"]
    assert len(all_urls) == 12
    assert not any(spec.action == "crawl" for spec in all_specs)

    # Quota filled by new articles in this page: must NOT derive a next crawl page.
    defaulted = run_crawl({})
    fetch_default = [spec for spec in defaulted if spec.action == "fetch_article"]
    assert len(fetch_default) == 5  # default payload.limit == 5
    assert not any(spec.action == "crawl" for spec in defaulted)

    first = run_crawl({"limit": 3})
    fetch_first = [spec for spec in first if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_first] == all_urls[:3]
    assert not any(spec.action == "crawl" for spec in first)
    assert all(spec.idempotency_key.startswith("psyche:article:") for spec in fetch_first)

    # Skipping anchored articles frees quota; next page carries remaining quota.
    existing = [
        f"psyche:article:{all_urls[0]}",
        f"psyche:article:{all_urls[1]}",
    ]
    skipped = run_crawl({"limit": 3, "existing_entity_keys": existing})
    fetch_skipped = [spec for spec in skipped if spec.action == "fetch_article"]
    cont_skipped = [spec for spec in skipped if spec.action == "crawl"]
    assert [spec.target_url for spec in fetch_skipped] == [all_urls[2]]
    assert len(cont_skipped) == 1
    assert cont_skipped[0].params == {"offset": 3, "limit": 2}

    next_page = run_crawl({"offset": 3, "limit": 2, "existing_entity_keys": existing})
    fetch_next = [spec for spec in next_page if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_next] == all_urls[3:5]
    assert not any(spec.action == "crawl" for spec in next_page)

    # Entire first page skipped: carry full limit to the next page.
    all_skipped = run_crawl({"limit": 2, "existing_entity_keys": existing})
    assert not any(spec.action == "fetch_article" for spec in all_skipped)
    cont_all = [spec for spec in all_skipped if spec.action == "crawl"]
    assert len(cont_all) == 1 and cont_all[0].params == {"offset": 2, "limit": 2}

    tail = run_crawl({"offset": 10, "limit": 5})
    fetch_tail = [spec for spec in tail if spec.action == "fetch_article"]
    assert len(fetch_tail) == 2
    assert all(spec.action == "fetch_article" for spec in tail)

    repeated = run_crawl({"limit": 3})
    assert [s.idempotency_key for s in repeated if s.action == "fetch_article"] == [
        s.idempotency_key for s in fetch_first
    ]


def test_fetch_guide_contract_markdown_and_metadata() -> None:
    fake = FakeHTTPTransport()
    fake.add(GUIDE_URL, _fixture("article_guide.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    target = f"{GUIDE_URL}?utm_source=newsletter#top"
    result = _connector().run(_task(action="fetch_article", url=target), ctx)

    assert len(result.records) == 1
    record = result.records[0]
    data = record.data
    assert record.schema_id == "article.item"
    assert record.schema_version == "1.0"
    assert record.entity_key == f"psyche:article:{GUIDE_URL}"
    assert len(record.content_hash) == 64
    assert data["title"] == "How to deal with troubling thoughts"
    assert data["url"] == GUIDE_URL
    assert data["domain_tag"] == "psychology"
    assert data["author"] == "Nick Wignall"
    assert data["published_at"] == "2020-05-18"
    assert data["section_path"] == ["Guides", "Heal", "Anxiety"]
    assert data["lang"] == "en"
    assert data["extra"]["content_type"] == "Guides"
    markdown = data["content_markdown"]
    assert data["word_count"] == count_words(markdown)
    assert data["word_count"] > 500
    assert "Jasmine came to see me in therapy" in markdown
    assert "## What to do" in markdown
    assert "**Acknowledge and label your intrusive thoughts**" in markdown
    assert "## Disclaimer" in markdown
    lowered = markdown.lower()
    for noise in ("saveshare", "prefer psyche on google", "sidebar"):
        assert noise not in lowered
    assert fake.calls[0]["impersonate"] == "chrome"


def test_fetch_idea_contract_markdown_and_metadata() -> None:
    fake = FakeHTTPTransport()
    fake.add(IDEA_URL, _fixture("article_idea.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(action="fetch_article", url=IDEA_URL), ctx)

    assert len(result.records) == 1
    data = result.records[0].data
    assert data["title"] == "A touch of absurdity can help to wrap your mind around reality"
    assert data["url"] == IDEA_URL
    assert data["domain_tag"] == "psychology"
    assert data["author"] == "David Robson"
    assert data["published_at"] == "2020-05-18"
    assert data["section_path"] == ["Ideas", "Transcend", "Altered states"]
    assert data["extra"]["content_type"] == "Ideas"
    markdown = data["content_markdown"]
    assert data["word_count"] == count_words(markdown)
    assert data["word_count"] > 500
    assert "Mulholland Drive" in markdown
    assert "$125,000" in markdown
    assert "Syndicate this idea" not in markdown


def test_short_or_non_article_page_is_filtered() -> None:
    short_url = "https://psyche.co/guides/short-notice"
    fake = FakeHTTPTransport()
    fake.add(
        short_url,
        "<html><body><h1>Notice</h1>"
        "<div class='article-content'><p>Short notice only.</p></div></body></html>",
        content_type="text/html",
    )
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    short_result = _connector().run(_task(action="fetch_article", url=short_url), ctx)
    assert short_result.records == []
    assert len(short_result.events) == 1
    assert "short" in short_result.events[0].message.lower()

    video_url = "https://psyche.co/videos/some-film"
    fake2 = FakeHTTPTransport()
    fake2.add(video_url, "<html><body><p>Video page.</p></body></html>", content_type="text/html")
    ctx2 = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake2)
    video_result = _connector().run(_task(action="fetch_article", url=video_url), ctx2)
    assert video_result.records == []
    assert len(video_result.events) == 1
    assert "unsupported section" in video_result.events[0].message

    missing_url = "https://psyche.co/ideas/no-content"
    fake3 = FakeHTTPTransport()
    fake3.add(missing_url, "<html><body><nav>Menu</nav><p>Nothing.</p></body></html>", content_type="text/html")
    ctx3 = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake3)
    missing_result = _connector().run(_task(action="fetch_article", url=missing_url), ctx3)
    assert missing_result.records == []
    assert len(missing_result.events) == 1
    assert "container missing" in missing_result.events[0].message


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
    probe_fake.add(SITEMAP_URL, _fixture("sitemap_sample.xml"), content_type="application/xml")
    probe_ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=probe_fake)
    discovered = connector.run(_task(params={"limit": 100}), probe_ctx).next_tasks
    article_urls = [spec.target_url for spec in discovered if spec.action == "fetch_article"]
    assert len(article_urls) == 12

    fake = FakeHTTPTransport()
    for _ in range(12):
        fake.add(SITEMAP_URL, _fixture("sitemap_sample.xml"), content_type="application/xml")
    for url in article_urls:
        body = _fixture("article_guide.html") if "/guides/" in url else _fixture("article_idea.html")
        fake.add(url, body, content_type="text/html")

    first_processed = _run_graph_worker(tmp_path, fake, _task(params={"limit": 2}))
    assert len(first_processed) == 3  # crawl + 2 articles (quota filled, no next page)
    assert _record_count(tmp_path) == 2
    article_calls_first = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_first == 2

    # Second run skips anchored articles, pages once with remaining quota, fetches next 2.
    rerun = _task(params={"limit": 2})
    second_processed = _run_graph_worker(tmp_path, fake, rerun)
    assert len(second_processed) == 4  # crawl + continuation crawl + 2 new articles
    assert _record_count(tmp_path) == 4
    article_calls_second = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_second == 4

    # Third run with a large quota drains the remaining 8 unanchored articles.
    rerun_rest = _task(params={"limit": 100})
    third_processed = _run_graph_worker(tmp_path, fake, rerun_rest)
    assert len(third_processed) == 9  # crawl + 8 remaining articles
    assert _record_count(tmp_path) == 12
    article_calls_third = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_third == 12

    # Fourth run: all 12 anchored; old pages skipped without any article HTTP request.
    rerun_all = _task(params={"limit": 2})
    fourth_processed = _run_graph_worker(tmp_path, fake, rerun_all)
    assert len(fourth_processed) == 6  # crawl + 5 continuation crawl pages, no fetch tasks
    assert _record_count(tmp_path) == 12
    article_calls_after = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_after == article_calls_third

    task_store = TaskStore(tmp_path / "tasks.db")
    try:
        for task in (rerun, rerun_rest, rerun_all):
            stored = task_store.get_task(task.task_id)
            assert stored is not None and stored.status == "succeeded"
    finally:
        task_store.close()


def test_record_serialized_data_is_deterministic_json() -> None:
    fake = FakeHTTPTransport()
    fake.add(GUIDE_URL, _fixture("article_guide.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    first = _connector().run(_task(action="fetch_article", url=GUIDE_URL), ctx).records[0]
    json.dumps(first.data)
    assert first.record_id == uuid.uuid5(uuid.NAMESPACE_URL, first.entity_key).hex
