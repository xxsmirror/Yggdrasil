"""Offline tests for the Barbell Medicine long-form corpus plugin."""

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
SITE_ID = "barbell_medicine"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIELDS = "id,date,date_gmt,link,slug,title,categories"
PAGE1_URL = (
    "https://www.barbellmedicine.com/wp-json/wp/v2/posts"
    f"?per_page=100&page=1&_fields={FIELDS}"
)
PAGE2_URL = (
    "https://www.barbellmedicine.com/wp-json/wp/v2/posts"
    f"?per_page=100&page=2&_fields={FIELDS}"
)
ARTICLE_URL = "https://www.barbellmedicine.com/blog/is-cortisol-belly-real/"
FIXED_NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def _task(
    *,
    action: str = "crawl",
    url: str | None = None,
    params: dict | None = None,
    key: str = "barbell_medicine:graph:crawl:",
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


def test_wp_rest_discovery_pagination_dedupe_and_filtering() -> None:
    page1 = [
        {
            "id": 10,
            "date_gmt": "2026-12-20T10:00:00",
            "link": "https://www.barbellmedicine.com/blog/post-a/",
            "slug": "post-a",
            "title": {"rendered": "Post A"},
            "categories": [1],
        },
        {
            "id": 11,
            "date_gmt": "2026-12-19T10:00:00",
            "link": "https://www.barbellmedicine.com/about/",
            "slug": "about",
            "title": {"rendered": "About"},
            "categories": [],
        },
    ]
    page2 = [
        {
            "id": 10,
            "date_gmt": "2026-12-20T10:00:00",
            "link": "https://www.barbellmedicine.com/blog/post-a/?utm_source=feed",
            "slug": "post-a",
            "title": {"rendered": "Post A"},
            "categories": [1],
        },
        {
            "id": 12,
            "date_gmt": "2026-12-18T10:00:00",
            "link": "https://www.barbellmedicine.com/blog/post-b/",
            "slug": "post-b",
            "title": {"rendered": "Post B &amp; More"},
            "categories": [2],
        },
    ]
    fake = FakeHTTPTransport()
    fake.add(
        PAGE1_URL,
        json.dumps(page1),
        content_type="application/json",
        headers={"X-WP-TotalPages": "2"},
    )
    fake.add(
        PAGE2_URL,
        json.dumps(page2),
        content_type="application/json",
        headers={"X-WP-TotalPages": "2"},
    )
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(params={"limit": 10}), ctx)
    fetches = [spec for spec in result.next_tasks if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetches] == [
        "https://www.barbellmedicine.com/blog/post-a",
        "https://www.barbellmedicine.com/blog/post-b",
    ]
    assert not any(spec.action == "crawl" for spec in result.next_tasks)
    assert [call["url"] for call in fake.calls] == [PAGE1_URL, PAGE2_URL]


def test_discovery_reads_real_fixture_pages() -> None:
    fake = FakeHTTPTransport()
    fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "2"})
    fake.add(PAGE2_URL, _fixture("wp_posts_page2.json"), content_type="application/json", headers={"X-WP-TotalPages": "2"})
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(params={"limit": 20}), ctx)
    fetches = [spec for spec in result.next_tasks if spec.action == "fetch_article"]
    urls = [spec.target_url for spec in fetches]
    assert len(urls) == 6
    assert len(set(urls)) == 6
    assert all("/blog/" in url for url in urls)


def test_crawl_limit_batches_and_continuation_cursor() -> None:
    connector = _connector()

    def run_crawl(params: dict) -> list:
        fake = FakeHTTPTransport()
        fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "2"})
        fake.add(PAGE2_URL, _fixture("wp_posts_page2.json"), content_type="application/json", headers={"X-WP-TotalPages": "2"})
        ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
        return connector.run(_task(params=params), ctx).next_tasks

    all_specs = run_crawl({"limit": 100})
    all_urls = [spec.target_url for spec in all_specs if spec.action == "fetch_article"]
    assert len(all_urls) == 6
    assert not any(spec.action == "crawl" for spec in all_specs)

    # Quota filled by new articles in this page: must NOT derive a next crawl page.
    defaulted = run_crawl({})
    fetch_default = [spec for spec in defaulted if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_default] == all_urls[:5]  # default limit 5
    assert not any(spec.action == "crawl" for spec in defaulted)

    first = run_crawl({"limit": 2})
    fetch_first = [spec for spec in first if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_first] == all_urls[:2]
    assert not any(spec.action == "crawl" for spec in first)
    assert all(spec.idempotency_key.startswith("barbell_medicine:article:") for spec in fetch_first)

    # Skipping one anchored article in the 2-item page leaves 1 quota for the next page.
    existing_one = [f"barbell_medicine:article:{all_urls[0]}"]
    skipped_one = run_crawl({"limit": 2, "existing_entity_keys": existing_one})
    fetch_skipped_one = [spec for spec in skipped_one if spec.action == "fetch_article"]
    cont_skipped_one = [spec for spec in skipped_one if spec.action == "crawl"]
    assert [spec.target_url for spec in fetch_skipped_one] == [all_urls[1]]
    assert len(cont_skipped_one) == 1
    assert cont_skipped_one[0].params == {"offset": 2, "limit": 1}

    next_page = run_crawl(
        {"offset": 2, "limit": 1, "existing_entity_keys": existing_one}
    )
    fetch_next = [spec for spec in next_page if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_next] == [all_urls[2]]
    assert not any(spec.action == "crawl" for spec in next_page)

    # Entire page skipped: carry the full remaining quota to the next page.
    existing_two = [
        f"barbell_medicine:article:{all_urls[0]}",
        f"barbell_medicine:article:{all_urls[1]}",
    ]
    skipped_all = run_crawl({"limit": 2, "existing_entity_keys": existing_two})
    assert not any(spec.action == "fetch_article" for spec in skipped_all)
    cont_all = [spec for spec in skipped_all if spec.action == "crawl"]
    assert len(cont_all) == 1 and cont_all[0].params == {"offset": 2, "limit": 2}

    tail = run_crawl({"offset": 4, "limit": 5})
    fetch_tail = [spec for spec in tail if spec.action == "fetch_article"]
    assert len(fetch_tail) == 2
    assert all(spec.action == "fetch_article" for spec in tail)

    repeated = run_crawl({"limit": 2})
    assert [s.idempotency_key for s in repeated if s.action == "fetch_article"] == [
        s.idempotency_key for s in fetch_first
    ]


def test_fetch_article_contract_markdown_and_metadata() -> None:
    fake = FakeHTTPTransport()
    fake.add(ARTICLE_URL, _fixture("article_main.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    target = f"{ARTICLE_URL}?utm_source=newsletter#top"
    result = _connector().run(_task(action="fetch_article", url=target), ctx)

    assert len(result.records) == 1
    record = result.records[0]
    data = record.data
    assert record.schema_id == "article.item"
    assert record.schema_version == "1.0"
    assert record.entity_key == "barbell_medicine:article:https://www.barbellmedicine.com/blog/is-cortisol-belly-real"
    assert len(record.content_hash) == 64
    assert data["title"] == "Is Cortisol Belly Real? What the Evidence Says About Stress and Belly Fat"
    assert data["url"] == "https://www.barbellmedicine.com/blog/is-cortisol-belly-real"
    assert data["domain_tag"] == "fitness_health"
    assert data["author"] == "Jordan Feigenbaum, MD, MS"
    assert data["published_at"] == "2026-12-26"
    assert data["section_path"] == ["Nutrition"]
    assert data["lang"] == "en"
    markdown = data["content_markdown"]
    assert data["word_count"] == count_words(markdown)
    assert data["word_count"] > 500
    assert "Cortisol really can change where your body stores fat" in markdown
    assert "The people it happens to are rare" in markdown
    lowered = markdown.lower()
    for noise in (
        "whatsapp",
        "telegram",
        "barbell medicine vital 5",
        "free bbm vital 5 action plan",
        "subscribe",
        "published by",
        "leave a comment",
        "add a comment",
    ):
        assert noise not in lowered
    assert "references" in lowered  # article references stay in the body


def test_short_or_non_article_page_is_filtered() -> None:
    fake = FakeHTTPTransport()
    short_url = "https://www.barbellmedicine.com/blog/short-notice/"
    fake.add(
        short_url,
        "<html><body><h1 class='bbm-single-title'>Notice</h1>"
        "<div class='bbm-single-content'><p>Short notice only.</p></div></body></html>",
        content_type="text/html",
    )
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    short_result = _connector().run(_task(action="fetch_article", url=short_url), ctx)
    assert short_result.records == []
    assert len(short_result.events) == 1
    assert "short" in short_result.events[0].message.lower()

    fake2 = FakeHTTPTransport()
    podcast_url = "https://www.barbellmedicine.com/blog/podcast-episode/"
    fake2.add(podcast_url, "<html><body><nav>Menu</nav><p>Episode notes.</p></body></html>", content_type="text/html")
    ctx2 = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake2)
    missing_result = _connector().run(_task(action="fetch_article", url=podcast_url), ctx2)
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
    probe_fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "1"})
    probe_ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=probe_fake)
    discovered = connector.run(_task(params={"limit": 100}), probe_ctx).next_tasks
    article_urls = [spec.target_url for spec in discovered if spec.action == "fetch_article"]
    assert len(article_urls) == 3

    fake = FakeHTTPTransport()
    fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "1"})
    for url in article_urls:
        fake.add(url, _fixture("article_main.html"), content_type="text/html")

    processed = _run_graph_worker(tmp_path, fake, _task(params={"limit": 2}))
    assert len(processed) == 3  # crawl + 2 articles (quota filled, no next page)
    assert _record_count(tmp_path) == 2
    article_calls_first = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_first == 2

    # Second run skips anchored articles, pages once, then fetches the last article.
    fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "1"})
    fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "1"})
    rerun = _task(params={"limit": 2})
    second_processed = _run_graph_worker(tmp_path, fake, rerun)
    assert len(second_processed) == 3  # crawl + continuation crawl + 1 new article
    assert _record_count(tmp_path) == 3
    article_calls_second = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_second == 3

    # Third run: all 3 anchored; page skipping must not re-fetch any article page.
    fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "1"})
    fake.add(PAGE1_URL, _fixture("wp_posts_page1.json"), content_type="application/json", headers={"X-WP-TotalPages": "1"})
    rerun_all = _task(params={"limit": 2})
    third_processed = _run_graph_worker(tmp_path, fake, rerun_all)
    assert len(third_processed) == 2
    assert _record_count(tmp_path) == 3
    article_calls_after = sum(1 for call in fake.calls if call["url"] in article_urls)
    assert article_calls_after == article_calls_second

    task_store = TaskStore(tmp_path / "tasks.db")
    try:
        for task in (rerun, rerun_all):
            stored = task_store.get_task(task.task_id)
            assert stored is not None and stored.status == "succeeded"
    finally:
        task_store.close()


def test_record_id_is_deterministic() -> None:
    fake = FakeHTTPTransport()
    fake.add(ARTICLE_URL, _fixture("article_main.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    record = _connector().run(_task(action="fetch_article", url=ARTICLE_URL), ctx).records[0]
    assert record.record_id == uuid.uuid5(uuid.NAMESPACE_URL, record.entity_key).hex
    json.dumps(record.data)
