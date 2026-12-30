"""Offline tests for the CORE Econ long-form corpus plugin."""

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
SITE_ID = "core_econ"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
MICRO_TOC_URL = "https://books.core-econ.org/the-economy/microeconomics/0-3-contents.html"
MACRO_TOC_URL = "https://books.core-econ.org/the-economy/macroeconomics/0-3-contents.html"
FEASIBLE_URL = (
    "https://books.core-econ.org/the-economy/microeconomics/"
    "03-scarcity-wellbeing-04-feasible-set.html"
)
PRODUCTION_URL = (
    "https://books.core-econ.org/the-economy/microeconomics/"
    "01-prosperity-inequality-06-production-function.html"
)
FIXED_NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


def _task(
    *,
    action: str = "crawl",
    url: str | None = None,
    params: dict | None = None,
    key: str = "core_econ:graph:crawl:",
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


def _toc_fake() -> FakeHTTPTransport:
    fake = FakeHTTPTransport()
    fake.add(
        MICRO_TOC_URL,
        _fixture("microeconomics_contents.html"),
        content_type="text/html",
    )
    fake.add(
        MACRO_TOC_URL,
        _fixture("macroeconomics_contents.html"),
        content_type="text/html",
    )
    return fake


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


def test_toc_discovery_section_path_and_filters() -> None:
    fake = _toc_fake()
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(params={"limit": 1000}), ctx)
    fetches = [spec for spec in result.next_tasks if spec.action == "fetch_article"]
    assert len(fetches) == 291
    assert len({spec.target_url for spec in fetches}) == 291
    assert not any(spec.action == "crawl" for spec in result.next_tasks)

    first = fetches[0]
    assert first.target_url == (
        "https://books.core-econ.org/the-economy/microeconomics/"
        "01-prosperity-inequality-01-ibn-battuta.html"
    )
    assert first.params["section_path"] == [
        "The Economy 2.0: Microeconomics",
        "Unit 1: Prosperity, inequality, and planetary limits",
    ]
    assert first.params["title"] == "1.1 Ibn Battuta’s fourteenth-century travels in a flat world"

    last = fetches[-1]
    assert last.params["book"] == "The Economy 2.0: Macroeconomics"
    assert last.params["section_path"][0] == "The Economy 2.0: Macroeconomics"
    assert last.params["section_path"][1].startswith("Unit 10:")

    urls = [spec.target_url for spec in fetches]
    assert not any("0-4-preface" in url for url in urls)
    assert not any("50-02-glossary" in url for url in urls)
    assert not any("50-05-index" in url for url in urls)

    micro_count = sum("microeconomics/" in url for url in urls)
    assert micro_count == 148
    assert len(urls) - micro_count == 143
    assert [call["url"] for call in fake.calls] == [MICRO_TOC_URL, MACRO_TOC_URL]


def test_crawl_limit_batches_and_continuation_cursor() -> None:
    connector = _connector()

    def run_crawl(params: dict) -> list:
        ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=_toc_fake())
        return connector.run(_task(params=params), ctx).next_tasks

    all_specs = run_crawl({"limit": 1000})
    all_urls = [spec.target_url for spec in all_specs if spec.action == "fetch_article"]
    assert len(all_urls) == 291
    assert not any(spec.action == "crawl" for spec in all_specs)

    # Quota filled by new articles in this page: must NOT derive a next crawl page.
    defaulted = run_crawl({})
    fetch_default = [spec for spec in defaulted if spec.action == "fetch_article"]
    assert len(fetch_default) == 5  # default payload.limit == 5
    assert not any(spec.action == "crawl" for spec in defaulted)

    first = run_crawl({"limit": 2})
    fetch_first = [spec for spec in first if spec.action == "fetch_article"]
    assert [spec.target_url for spec in fetch_first] == all_urls[:2]
    assert not any(spec.action == "crawl" for spec in first)
    assert all(spec.idempotency_key.startswith("core_econ:article:") for spec in fetch_first)

    # Skipping anchored articles frees quota; next page carries remaining quota.
    existing = [
        f"core_econ:article:{all_urls[0]}",
        f"core_econ:article:{all_urls[1]}",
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

    tail = run_crawl({"offset": 288, "limit": 5})
    fetch_tail = [spec for spec in tail if spec.action == "fetch_article"]
    assert len(fetch_tail) == 3
    assert all(spec.action == "fetch_article" for spec in tail)

    repeated = run_crawl({"limit": 2})
    assert [s.idempotency_key for s in repeated if s.action == "fetch_article"] == [
        s.idempotency_key for s in fetch_first
    ]


def test_fetch_section_math_tables_definitions_and_section_path() -> None:
    fake = FakeHTTPTransport()
    fake.add(FEASIBLE_URL, _fixture("article_feasible_set.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    target = f"{FEASIBLE_URL}?utm_source=newsletter#top"
    section_path = [
        "The Economy 2.0: Microeconomics",
        "Unit 3: Doing the best you can: Scarcity, wellbeing, and working hours",
    ]
    result = _connector().run(
        _task(
            action="fetch_article",
            url=target,
            params={"section_path": section_path},
        ),
        ctx,
    )

    assert len(result.records) == 1
    record = result.records[0]
    data = record.data
    assert record.schema_id == "article.item"
    assert record.schema_version == "1.0"
    assert record.entity_key == f"core_econ:article:{FEASIBLE_URL}"
    assert len(record.content_hash) == 64
    assert data["title"] == "3.4 The feasible set"
    assert data["url"] == FEASIBLE_URL
    assert data["domain_tag"] == "finance_econ"
    assert data["author"] == "The CORE Team"
    assert data["published_at"] == "2023-01-26"
    assert data["section_path"] == section_path
    assert data["lang"] == "en"
    assert data["extra"]["book"] == "The Economy 2.0: Microeconomics"
    assert data["extra"]["unit"].startswith("Unit 3:")

    markdown = data["content_markdown"]
    assert data["word_count"] == count_words(markdown)
    assert data["word_count"] > 500
    # Definitions keep their term/description shape.
    assert "**opportunity cost**" in markdown
    assert "**budget constraint**" in markdown
    assert "What you lose when you choose one action" in markdown
    # Inline \(...\) and display \[...\] TeX survive as Markdown math.
    assert "if he works for $h$ hours at a wage $w$" in markdown
    assert "$$\nc = w(24 - t)\n$$" in markdown
    # Tables become Markdown tables.
    assert "| Hours of work | 0 | 2 | 4 |" in markdown
    assert "| --- | --- | --- |" in markdown
    assert "| Consumption (€) | 0 | 60 | 120 |" in markdown
    assert "NAV_NOISE" not in markdown
    assert fake.calls[0]["impersonate"] == "chrome"


def test_fetch_section_preserves_multiline_align_math() -> None:
    fake = FakeHTTPTransport()
    fake.add(PRODUCTION_URL, _fixture("article_production.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    section_path = [
        "The Economy 2.0: Microeconomics",
        "Unit 1: Prosperity, inequality, and planetary limits",
    ]
    result = _connector().run(
        _task(
            action="fetch_article",
            url=PRODUCTION_URL,
            params={"section_path": section_path},
        ),
        ctx,
    )

    data = result.records[0].data
    assert data["title"].startswith("1.6 Explaining the flat part of the hockey stick")
    assert data["section_path"] == section_path
    markdown = data["content_markdown"]
    assert markdown.startswith("## 1.6 ")
    assert "**factor of production**" in markdown
    assert "**average product**" in markdown
    assert "$$\n\\begin{align*}\n" in markdown
    assert "\\text{average product of labour} &=" in markdown
    assert "\\end{align*}\n$$" in markdown
    assert "$$\nY = f(X)\n$$" in markdown
    assert "| Labour input (number of farmers) | Grain output (kg) |" in markdown


def test_excluded_noise_containers_are_dropped() -> None:
    url = "https://books.core-econ.org/the-economy/microeconomics/01-prosperity-inequality-02-historys-hockey-stick.html"
    body = "\n\n".join(
        f"<p>Paragraph {index} with enough words to keep this section meaningful. "
        "The paragraph repeats ordinary economics prose so the word count stays above the floor.</p>"
        for index in range(12)
    )
    html = (
        "<html><head><title>1.2 History’s hockey stick – Microeconomics</title></head><body>"
        "<nav>SITE_NAV_NOISE</nav>"
        "<div class='content'>"
        "<h1>Unit 1 Prosperity</h1>"
        "<div class='chapter-opener-wrapper'><p>OPENER_NOISE</p></div>"
        "<h2>1.2 History’s hockey stick</h2>"
        "<div class='box citation'><h3>How to cite this unit</h3><p>CITATION_NOISE</p></div>"
        f"{body}"
        "</div></body></html>"
    )
    fake = FakeHTTPTransport()
    fake.add(url, html, content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    result = _connector().run(_task(action="fetch_article", url=url), ctx)
    markdown = result.records[0].data["content_markdown"]
    assert "Paragraph 0" in markdown
    for noise in ("SITE_NAV_NOISE", "OPENER_NOISE", "CITATION_NOISE", "How to cite this unit"):
        assert noise not in markdown
    assert markdown.startswith("## 1.2 History’s hockey stick")


def test_short_or_missing_container_is_filtered() -> None:
    short_url = (
        "https://books.core-econ.org/the-economy/microeconomics/"
        "01-prosperity-inequality-14-summary.html"
    )
    fake = FakeHTTPTransport()
    fake.add(
        short_url,
        "<html><body><div class='content'><h2>1.14 Summary</h2>"
        "<p>Short summary only.</p></div></body></html>",
        content_type="text/html",
    )
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    short_result = _connector().run(_task(action="fetch_article", url=short_url), ctx)
    assert short_result.records == []
    assert len(short_result.events) == 1
    assert "short" in short_result.events[0].message.lower()

    missing_url = (
        "https://books.core-econ.org/the-economy/macroeconomics/"
        "01-supply-side-macroeconomy-01-jobs-wages.html"
    )
    fake2 = FakeHTTPTransport()
    fake2.add(missing_url, "<html><body><nav>Menu</nav><p>No content.</p></body></html>", content_type="text/html")
    ctx2 = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake2)
    missing_result = _connector().run(_task(action="fetch_article", url=missing_url), ctx2)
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


def _small_contents_html(book_slug: str, sections: list[tuple[str, str]]) -> str:
    items = "\n".join(
        f'<li class="toc-entry-title"><a href="{href}">'
        f'<span class="toc-entry-text">{title}</span></a></li>'
        for href, title in sections
    )
    return (
        "<html><body><div class='content'><ol class='toc-list'>"
        '<li class="toc-entry-title"><span class="toc-entry-text">1—Unit One</span>'
        f'<ol class="toc-list">{items}</ol></li>'
        "</ol></div></body></html>"
    )


def test_incremental_resume_skips_already_fetched_sections(tmp_path: Path) -> None:
    micro_html = _small_contents_html(
        "microeconomics",
        [
            ("01-prosperity-inequality-01-ibn-battuta.html", "1.1 First"),
            ("01-prosperity-inequality-02-historys-hockey-stick.html", "1.2 Second"),
            ("01-prosperity-inequality-03-climate-change.html", "1.3 Third"),
        ],
    )
    macro_html = _small_contents_html(
        "macroeconomics",
        [("01-supply-side-macroeconomy-01-jobs-wages.html", "1.1 Macro first")],
    )
    section_urls = [
        "https://books.core-econ.org/the-economy/microeconomics/"
        "01-prosperity-inequality-01-ibn-battuta.html",
        "https://books.core-econ.org/the-economy/microeconomics/"
        "01-prosperity-inequality-02-historys-hockey-stick.html",
        "https://books.core-econ.org/the-economy/microeconomics/"
        "01-prosperity-inequality-03-climate-change.html",
        "https://books.core-econ.org/the-economy/macroeconomics/"
        "01-supply-side-macroeconomy-01-jobs-wages.html",
    ]

    fake = FakeHTTPTransport()
    for _ in range(6):
        fake.add(MICRO_TOC_URL, micro_html, content_type="text/html")
        fake.add(MACRO_TOC_URL, macro_html, content_type="text/html")
    for url in section_urls:
        fake.add(url, _fixture("article_feasible_set.html"), content_type="text/html")

    first_processed = _run_graph_worker(tmp_path, fake, _task(params={"limit": 2}))
    assert len(first_processed) == 3  # crawl + 2 articles (quota filled, no next page)
    assert _record_count(tmp_path) == 2
    article_calls_first = sum(1 for call in fake.calls if call["url"] in section_urls)
    assert article_calls_first == 2

    # Second run skips anchored sections, pages once, fetches the remaining 2.
    rerun = _task(params={"limit": 2})
    second_processed = _run_graph_worker(tmp_path, fake, rerun)
    assert len(second_processed) == 4  # crawl + continuation crawl + 2 new articles
    assert _record_count(tmp_path) == 4
    article_calls_second = sum(1 for call in fake.calls if call["url"] in section_urls)
    assert article_calls_second == 4

    # Third run: all 4 anchored; pages are skipped without any section HTTP request.
    fake.add(MICRO_TOC_URL, micro_html, content_type="text/html")
    fake.add(MACRO_TOC_URL, macro_html, content_type="text/html")
    fake.add(MICRO_TOC_URL, micro_html, content_type="text/html")
    fake.add(MACRO_TOC_URL, macro_html, content_type="text/html")
    rerun_all = _task(params={"limit": 2})
    third_processed = _run_graph_worker(tmp_path, fake, rerun_all)
    assert len(third_processed) == 2  # initial crawl + continuation crawl, no fetch tasks
    assert _record_count(tmp_path) == 4
    article_calls_after = sum(1 for call in fake.calls if call["url"] in section_urls)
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
    fake.add(FEASIBLE_URL, _fixture("article_feasible_set.html"), content_type="text/html")
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)
    first = _connector().run(_task(action="fetch_article", url=FEASIBLE_URL), ctx).records[0]
    json.dumps(first.data)
    assert first.record_id == uuid.uuid5(uuid.NAMESPACE_URL, first.entity_key).hex
    assert first.data["section_path"] == ["The Economy 2.0: Microeconomics"]
