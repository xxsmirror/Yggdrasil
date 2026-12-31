"""Offline tests for the Douban rank plugin (book + movie charts via WatchWorker)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from yggdrasil.capabilities.http import HTTPClient
from yggdrasil.contracts.capabilities import GatedCapabilityContext
from yggdrasil.contracts.task import Task
from yggdrasil.runtime.plugin_loader import load_plugin
from yggdrasil.runtime.workers.watch import WatchWorker
from yggdrasil.storage.artifact_store import ArtifactStore
from yggdrasil.storage.record_store import EventStore, RecordStore
from yggdrasil.storage.task_store import TaskStore

SITES_DIR = Path(__file__).resolve().parents[1]
SITES_ROOT = SITES_DIR.parent
NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
BOOK_URL = "https://book.douban.com/chart"
MOVIE_URL = "https://movie.douban.com/chart"


def _book_item(sid: str, rank: int, title: str, meta: str, score_html: str, tags: str) -> str:
    return f"""
      <li class="media clearfix">
        <div class="media__img">
          <div class="rank-info fleft"><strong class="green-num-box">{rank}</strong></div>
          <a href="https://book.douban.com/subject/{sid}/">
            <img class="subject-cover" align="left" src="cover_{sid}.webp"/></a>
        </div>
        <div class="media__body">
          <h2 class="clearfix">
            <a class="fleft" href="https://book.douban.com/subject/{sid}/">{title}</a>
          </h2>
          <p class="subject-abstract color-gray">{meta}</p>
          <p class="clearfix w250 subject-rating">{score_html}</p>
          <div class="subject-tags">{tags}</div>
          <div class="clearfix w250 color-gray fright buyinfo">
            <span class="buy-info">
              <a href="https://book.douban.com/subject/{sid}/buylinks">纸质版 29.50元</a>
            </span>
          </div>
        </div>
      </li>
    """


def _book_html(rating_b: str = "8.7") -> bytes:
    items = "".join([
        _book_item(
            "34900001", 1, "活着", "余华 / 2012-8 / 作家出版社 / 59 / 精装",
            '<span class="allstar45 star-img fleft"></span>'
            '<span class="font-small fleft">9.4</span>'
            '<span class="fleft ml8 color-gray">(654321人评价)</span>',
            '<span class="tag">文学</span><span class="tag">连续上榜4个月</span>',
        ),
        _book_item(
            "34900002", 2, "长安的荔枝", "马伯庸 / 2022-10 / 湖南文艺出版社 / 45 / 平装",
            f'<span class="allstar40 star-img fleft"></span>'
            f'<span class="font-small fleft">{rating_b}</span>'
            f'<span class="fleft ml8 color-gray">(123456人评价)</span>',
            '<span class="tag">小说</span>',
        ),
        _book_item(
            "34900003", 3, "未评分新书", "测试作者 / 2026-12 / 测试出版社 / 平装",
            '暂无评分 <span class="fleft ml8 color-gray">评价人数不足</span>',
            '<span class="tag">文学</span>',
        ),
        _book_item(
            "34900004", 4, "置身事内", "兰小欢 / 2021-8 / 上海人民出版社 / 65 / 平装",
            '<span class="allstar45 star-img fleft"></span>'
            '<span class="font-small fleft">9.1</span>'
            '<span class="fleft ml8 color-gray">(98765人评价)</span>',
            '<span class="tag">非虚构</span><span class="tag">历史文化</span>',
        ),
    ])
    return f"""
    <html><body>
      <div id="content">
        <ul class="chart-dashed-list">{items}</ul>
      </div>
      <div class="aside"><a href="https://book.douban.com/subject/99999999/">边栏推广书</a></div>
    </body></html>
    """.encode()


def _movie_html(rating_c: str = "7.2") -> bytes:
    return f"""
    <html><body>
      <table>
        <tr class="item">
          <td class="pl2">
            <a href="https://movie.douban.com/subject/35000001/" title="沙丘2">  沙丘2
              <br/> Dune: Part Two / 沙丘瀚战(港) </a>
            <p class="pl">美国 / 科幻 冒险 / 丹尼斯·维伦纽瓦 / 提莫西·查拉梅 赞达亚</p>
          </td>
          <td><span class="rating_nums">7.7</span><span class="pl">(345678人评价)</span></td>
        </tr>
        <tr class="item">
          <td class="pl2">
            <a href="https://movie.douban.com/subject/35000002/">
              走走停停<br/>Gold or Shit </a>
            <p class="pl">2026-12-18(美国)<br/>中国大陆 / 剧情 / 爱德华·费尔南德斯 / 胡歌 高圆圆</p>
          </td>
          <td>暂无评分 <span class="pl">评价人数不足</span></td>
        </tr>
        <tr class="item">
          <td class="pl2">
            <a href="https://movie.douban.com/subject/35000003/">盟军敢死队</a>
            <p class="pl">美国 / 动作 战争 / 盖·里奇 / 亨利·卡维尔</p>
          </td>
          <td><span class="rating_nums">{rating_c}</span><span class="pl">(56789人评价)</span></td>
        </tr>
      </table>
    </body></html>
    """.encode()


class _FakeCurlResponse:
    def __init__(self, url: str, body: bytes) -> None:
        self.status_code = 200
        self.content = body
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self.url = url


class FakeImpersonateTransport:
    """Mock curl_cffi-style caller recording impersonate and serving queued pages."""

    def __init__(self) -> None:
        self.pages: dict[str, list[bytes]] = {}
        self.calls: list[dict[str, object]] = []

    def queue(self, url: str, body: bytes) -> None:
        self.pages.setdefault(url, []).append(body)

    def request(self, method, url, *, headers=None, cookies=None, data=None,
                params=None, timeout=None, impersonate=None):
        self.calls.append(
            {"method": method, "url": url, "headers": headers, "impersonate": impersonate}
        )
        queue = self.pages.get(url, [])
        body = queue.pop(0) if queue else b"<html><body></body></html>"
        return _FakeCurlResponse(url, body)


def _make_client(fake: FakeImpersonateTransport) -> HTTPClient:
    # MockTransport is mounted on the httpx path and never hit by real network;
    # impersonate="chrome" is served by fake via the curl_cffi transport seam.
    return HTTPClient(
        requests_per_minute=6000,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=b"mock-transport")
        ),
        impersonate_transport=fake,
        retry={"max_attempts": 1},
    )


def _ctx(client: HTTPClient, writer=None) -> GatedCapabilityContext:
    declared = ["http", "rate_limit", "retry"]
    providers = {"http": lambda: client}
    if writer is not None:
        declared.append("artifact_writer")
        providers["artifact_writer"] = lambda: writer
    return GatedCapabilityContext(declared=declared, providers=providers)


def _task(action: str, url: str, board: str, task_id: str = "t1") -> Task:
    return Task(
        task_id=task_id,
        site_id="douban_rank",
        worker_type="watch",
        action=action,
        target_url=url,
        params={"board": board},
        idempotency_key=f"{task_id}:{board}",
        priority=10,
        next_run_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


def _connector():
    plugin = load_plugin(SITES_ROOT, "douban_rank")
    return plugin["connector"]


def test_manifest_and_full_layout() -> None:
    plugin = load_plugin(SITES_ROOT, "douban_rank")
    manifest = plugin["manifest"]
    assert manifest.site_id == "douban_rank"
    assert manifest.mode == "full"
    assert manifest.workers == ["watch"]
    assert plugin["parser"] is None
    assert plugin["connector"] is not None
    assert list(manifest.capabilities) == ["http", "rate_limit", "retry"]
    assert manifest.rate_limit.requests_per_minute == 6
    assert manifest.rate_limit.max_concurrency == 1
    schedules = manifest.schedules
    assert len(schedules) == 2
    by_action = {s.action: s for s in schedules}
    assert by_action["poll_book"].interval_seconds == 86400
    assert by_action["poll_book"].target_url == BOOK_URL
    assert by_action["poll_book"].params == {"board": "book_chart"}
    assert by_action["poll_movie"].interval_seconds == 86400
    assert by_action["poll_movie"].target_url == MOVIE_URL
    assert by_action["poll_movie"].params == {"board": "movie_chart"}


def test_no_forbidden_imports() -> None:
    from tests.architecture._linter import scan_file

    assert scan_file(SITES_DIR / "connector.py") == []
    assert not (SITES_DIR / "parser.py").exists()


def test_poll_book_parses_fields_and_saves_artifact() -> None:
    fake = FakeImpersonateTransport()
    fake.queue(BOOK_URL, _book_html())
    client = _make_client(fake)
    saved: list[bytes] = []

    def writer(data: bytes, **_kwargs):
        saved.append(data)
        return {"artifact_id": "art-book-1"}

    try:
        result = _connector().run(_task("poll_book", BOOK_URL, "book_chart"), _ctx(client, writer))
    finally:
        client.close()

    assert saved == [_book_html()]
    assert len(result.records) == 4
    assert [r.data["rank"] for r in result.records] == [1, 2, 3, 4]
    for rec in result.records:
        assert rec.schema_id == "ranking.item"
        assert rec.schema_version == "1.0"
        assert rec.artifact_id == "art-book-1"
        assert rec.data["board"] == "book_chart"
        assert rec.data["metric_name"] == "rating"
        assert isinstance(rec.data["tags"], list)
        assert isinstance(rec.data["extra"], dict)
    first, second, third, fourth = [r.data for r in result.records]
    assert result.records[0].entity_key == "douban:book:34900001"
    assert first["title"] == "活着"
    assert first["url"] == "https://book.douban.com/subject/34900001/"
    assert first["metric_value"] == 9.4
    assert "余华" in first["summary"] and "作家出版社" in first["summary"]
    assert first["tags"] == ["文学", "连续上榜4个月"]
    assert first["extra"]["votes"] == 654321
    assert first["extra"]["category"] is None
    assert second["metric_value"] == 8.7
    assert second["title"] == "长安的荔枝"
    assert third["metric_value"] is None
    assert third["extra"]["votes"] is None
    assert fourth["tags"] == ["非虚构", "历史文化"]
    assert fourth["extra"]["category"] == "非虚构"

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["impersonate"] == "chrome"
    headers = call["headers"]
    assert "Mozilla/5.0" in headers["User-Agent"]
    assert headers["Referer"] == "https://book.douban.com/"
    assert headers["Accept-Language"] == "zh-CN,zh;q=0.9"


def test_poll_movie_parses_aliases_and_unrated() -> None:
    fake = FakeImpersonateTransport()
    fake.queue(MOVIE_URL, _movie_html())
    client = _make_client(fake)
    try:
        result = _connector().run(
            _task("poll_movie", MOVIE_URL, "movie_chart"), _ctx(client)
        )
    finally:
        client.close()

    assert len(result.records) == 3
    assert [r.data["rank"] for r in result.records] == [1, 2, 3]
    a, b, c = result.records
    assert a.entity_key == "douban:movie:35000001"
    assert a.data["board"] == "movie_chart"
    assert a.data["title"] == "沙丘2"
    assert a.data["extra"]["aliases"] == ["Dune: Part Two", "沙丘瀚战(港)"]
    assert a.data["metric_value"] == 7.7
    assert "丹尼斯·维伦纽瓦" in a.data["summary"]
    assert a.data["extra"]["votes"] == 345678
    assert a.data["tags"] == ["电影", "新片榜"]

    assert b.data["title"] == "走走停停"
    assert b.data["extra"]["aliases"] == ["Gold or Shit"]
    assert b.data["metric_value"] is None
    assert b.data["extra"]["votes"] is None
    assert "2026-12-18(美国)" in b.data["summary"]
    assert "爱德华·费尔南德斯" in b.data["summary"]
    assert b.data["tags"] == ["电影", "新片榜"]
    assert c.data["metric_value"] == 7.2
    assert c.data["tags"] == ["电影", "新片榜"]
    assert fake.calls[0]["impersonate"] == "chrome"
    assert fake.calls[0]["headers"]["Referer"] == "https://movie.douban.com/"


class _Env:
    def __init__(self, tmp_path: Path, client: HTTPClient) -> None:
        self.task_store = TaskStore(tmp_path / "tasks.db")
        self.record_store = RecordStore(tmp_path / "records.db")
        self.event_store = EventStore(tmp_path / "events.db")
        self.artifact_store = ArtifactStore(tmp_path / "artifacts")
        self.worker = WatchWorker(
            task_store=self.task_store,
            artifact_store=self.artifact_store,
            record_store=self.record_store,
            event_store=self.event_store,
            sites_dir=SITES_ROOT,
            http_client=client,
        )

    def close(self, client: HTTPClient) -> None:
        client.close()
        self.task_store.close()
        self.record_store.close()
        self.event_store.close()


def _enqueue(
    env: _Env,
    idx: int,
    action: str,
    url: str,
    board: str,
    extra_params: dict | None = None,
) -> datetime:
    now = NOW + timedelta(hours=idx)
    params = {"board": board}
    if extra_params:
        params.update(extra_params)
    env.task_store.enqueue(
        Task(
            task_id=f"watch-{board}-{idx}",
            site_id="douban_rank",
            worker_type="watch",
            action=action,
            target_url=url,
            params=params,
            idempotency_key=f"watch:{board}:{idx}",
            priority=10,
            next_run_at=now,
            created_at=now,
            updated_at=now,
        ),
        now=now,
    )
    return now


def test_watch_worker_book_diff_rounds(tmp_path: Path) -> None:
    fake = FakeImpersonateTransport()
    client = _make_client(fake)
    env = _Env(tmp_path, client)
    try:
        def diffs() -> int:
            return len(env.event_store.query(event_type="diff_detected"))

        fake.queue(BOOK_URL, _book_html("8.7"))
        now = _enqueue(env, 1, "poll_book", BOOK_URL, "book_chart")
        env.worker.run_until_empty(now=now)
        assert diffs() == 4
        assert env.task_store.count_by_status("succeeded") == 1

        fake.queue(BOOK_URL, _book_html("8.7"))
        now = _enqueue(env, 2, "poll_book", BOOK_URL, "book_chart")
        env.worker.run_until_empty(now=now)
        assert diffs() == 4
        assert env.task_store.count_by_status("succeeded") == 2

        fake.queue(BOOK_URL, _book_html("8.9"))
        now = _enqueue(env, 3, "poll_book", BOOK_URL, "book_chart")
        env.worker.run_until_empty(now=now)
        assert diffs() == 5
        latest = env.record_store.latest("douban_rank", "douban:book:34900002")
        assert latest is not None and latest.data["metric_value"] == 8.9
        assert env.task_store.list_tasks(worker_type="graph") == []
        assert all(c["impersonate"] == "chrome" for c in fake.calls)
        assert len(fake.calls) == 3

        fake.queue(BOOK_URL, _book_html("9.1"))
        now = _enqueue(
            env, 4, "poll_book", BOOK_URL, "book_chart",
            extra_params={"fetch_details": True},
        )
        env.worker.run_until_empty(now=now)
        assert diffs() == 6
        graph_tasks = env.task_store.list_tasks(worker_type="graph")
        assert len(graph_tasks) == 1
        assert graph_tasks[0].params["entity_key"] == "douban:book:34900002"
    finally:
        env.close(client)


def test_watch_worker_movie_diff_rounds(tmp_path: Path) -> None:
    fake = FakeImpersonateTransport()
    client = _make_client(fake)
    env = _Env(tmp_path, client)
    try:
        def diffs() -> int:
            return len(env.event_store.query(event_type="diff_detected"))

        fake.queue(MOVIE_URL, _movie_html("7.2"))
        now = _enqueue(env, 1, "poll_movie", MOVIE_URL, "movie_chart")
        env.worker.run_until_empty(now=now)
        assert diffs() == 3

        fake.queue(MOVIE_URL, _movie_html("7.2"))
        now = _enqueue(env, 2, "poll_movie", MOVIE_URL, "movie_chart")
        env.worker.run_until_empty(now=now)
        assert diffs() == 3

        fake.queue(MOVIE_URL, _movie_html("7.4"))
        now = _enqueue(env, 3, "poll_movie", MOVIE_URL, "movie_chart")
        env.worker.run_until_empty(now=now)
        assert diffs() == 4
        latest = env.record_store.latest("douban_rank", "douban:movie:35000003")
        assert latest is not None and latest.data["metric_value"] == 7.4
        assert all(c["impersonate"] == "chrome" for c in fake.calls)
    finally:
        env.close(client)
