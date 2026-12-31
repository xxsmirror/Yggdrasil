# PLUGIN_API — 网站插件开发唯一速查单（AI 零读源码版）

> 只读本文件即可完成站点插件的设计、编写、离线测试、单站体检与商业拆包，无需阅读核心源码。
> Yggdrasil 是本地优先的模块化采集底座；**按平台建目录，平台内部按 `action` 扩展**。

## 1. 常用命令

```powershell
ygg site new <site_id> --mode <lite|full> --worker <graph|watch|media> [--force]
ygg site list
ygg site test <site_id> [action] [--action ACTION] [--save-debug]
ygg schedule run --once
ygg run --worker <watch|graph|media> [-c 4] [--once | --max-tasks 50]
ygg tasks purge [--status pending] [--worker graph] [--action fetch_entity] [--site <site_id>] [--apply]
ygg status
ygg-export <site_id> --out ./deliver/<site> --sink csv|excel|markdown|jsonl --worker <watch|graph|media> [--overwrite] [--plan-only]
```

- `site_id` 仅允许 `[a-zA-Z0-9_-]+`（拒绝路径穿越）；全局参数 `--data-dir` / `--sites-dir`。
- `ygg site test` 是单站即时体检：
  - **不写入正式 `tasks` 队列**（也不污染正式 records/events 库）、不受定时时间桶去重限制，同一秒可连跑多次。
  - 严格按该站点真实 `manifest.yaml`（含 `proxy_mode`、限速、能力门控）执行。
  - `action` 默认取显式参数 → `schedules[0].action` → `export.entry_action`；匹配 schedule 时自动带入其 `target_url` / `params`。
  - 终端打印耗时、状态、记录总数、前 5 条摘要（`entity_key`/`title`/指标）及落盘原始快照路径；`--save-debug` 额外把完整 JSON 报告写到 `<data_dir>/debug/`。失败退出码为 1。
  - 纯 Python 入口（供未来 `ygg ui` 直接复用）：`from yggdrasil.runtime.site_test import run_site_test`，返回 `SiteTestReport`。

## 2. 目录结构与长期扩展规范（平台 vs action）

一个**平台/网站**一个目录（如 `sites/douban/`、`sites/bilibili/`），**不要**给每个榜单或子接口单独建平台目录。
平台内新增业务线（如豆瓣图书榜、豆瓣电影榜）时新增 `action` 与子模块文件：

```text
sites/<site_id>/
  manifest.yaml     # 必填：元数据、proxy_mode、能力声明、限速、export、schedules
  connector.py      # full 必填：轻路由入口 run(task, ctx) -> PluginResult（只按 action 分发，不写具体业务）
  parser.py         # lite 必填：parse(artifact, raw_bytes) -> PluginResult；full 不需要
  rank.py           # 某个 action 的实现子模块（可多个：book.py / movie.py / search.py）
  _common.py        # 可选：站点内共享的私有解析、签名、字段清洗辅助（下划线前缀表示内部模块）
  schema.py         # 可选：schema_id 等常量
  tests/test_<site_id>.py   # 离线单测（pytest 自动发现）
```

- **轻路由示例（`connector.py`）**：
  ```python
  from . import book, movie

  def run(task, ctx):
      if task.action == "poll_book":
          return book.run(task, ctx)
      if task.action == "poll_movie":
          return movie.run(task, ctx)
      raise ValueError(f"unsupported action: {task.action}")
  ```
- **同站子模块之间必须用相对导入**：`from .rank import run`、`from . import _common`（loader 已将站点目录加载为独立包，相对导入在母仓与 `ygg-export` 拆包内都有效）。禁止 `import sites.xxx` 或裸 `import rank`（跨站同名冲突）。
- **lite vs full**：`lite` 由 worker 先拉 `task.target_url` 并存 Artifact，再调 `parser.parse(artifact, raw_bytes)`；`full` 直接调 `connector.run(task, ctx)` 自行采集（`parser.py` 可省略）。`connector`/`parser` 只返回 `PluginResult` 数据信封，不直接写库。

## 3. `manifest.yaml` 完整字段

```yaml
site_id: douban              # 必填，必须与目录名一致
name: Douban                 # 必填
version: "1.0"               # 必填
mode: full                   # 必填，lite | full
proxy_mode: direct           # 可选，inherit（默认）| direct（见下）
pool: daily_ranks            # 可选，单库逻辑分池，默认 "default"（见第 10 节）
archetype: snapshot          # 可选，5 种数据原形之一；缺省按 schema 契约推导
fetch_details: false         # 可选，watch 差分后是否派生 graph fetch_entity，默认 false
workers: [watch]             # 必填，非空数组（watch | graph | media）
capabilities: [http, artifact_writer]  # 声明用到的能力；未声明访问抛 CapabilityNotDeclaredError
external_bins: []            # 外部二进制声明（如 yt-dlp，站点代码不直接 subprocess）
rate_limit:                  # 必填，站点级限速与并发上限
  requests_per_minute: 6
  max_concurrency: 1
default_sinks: [json]        # 默认导出槽
export:                      # 必填，商业拆包与默认入口配置
  entry_worker: watch
  entry_action: poll_book
  default_sink: json
  extra_assets: []           # 随包额外资产相对路径
schedules:                   # 可选，默认 []；无状态定时发条规则
  - action: poll_book        # 自定义 action 名（对应 connector 路由）
    worker: watch            # watch | graph | media
    interval_seconds: 86400  # >= 10 秒；幂等键 sched:{site_id}:{action}:{worker}:{interval}:{params_hash}:{int(now)//interval}
    target_url: "https://book.douban.com/chart"   # 可选
    params: {board: book_chart}                  # 可选，轻量参数（勿塞大段 HTML）
    priority: 50             # 0..100，越小越优先
    enabled: true            # false 则调度器跳过
```

- **`proxy_mode` 代理策略**：
  - `"inherit"`（默认）：沿用全局 `YGG_HTTP_PROXY` / `YGG_HTTPS_PROXY`（及 httpx 环境代理机制）。
  - `"direct"`：**强制直连**。httpx 路径 `trust_env=False` 且忽略代理挂载；curl_cffi `impersonate` 路径传空代理关闭 libcurl 环境代理；也不再继承系统 `HTTP_PROXY`/`HTTPS_PROXY`。豆瓣 / B站 / 微信读书等国内站设 `direct` 即可与走代理的海外站 `-c N` 同池并发互不干扰。

## 4. `ctx` 能力与返回值

| 能力名 | 用法签名与要点 |
| --- | --- |
| `http` | `ctx.http.get(url, headers=, cookies=, params=, timeout=, impersonate=)`；`ctx.http.request(method, url, content=..., ...)`；`ctx.http.stream_get(url, ...)` 返回 `.iter_chunks(n)`。`impersonate="chrome"` 走 curl_cffi TLS 指纹。返回 `HTTPResponse`：`.status_code`、`.content: bytes`、`.headers`、`.url`、`.etag`、`.content_type`（**无 `.text`/`.json()` 解析方法**；JSON 用 `json.loads(resp.content)`，HTML 用 `resp.content.decode("utf-8", errors="ignore")`）。 |
| `artifact_writer` | `ctx.artifact_writer(data: bytes, source_url=, content_type=, http_status=, etag=) -> Artifact`：立即把原始字节写入 `ArtifactStore` 并返回完整元数据 `Artifact`。full 模式保存原始快照首选。 |
| `browser` | `ctx.browser.open_page(url)` → 页面对象 `.html/.title/.url/.responses`、`.wait_for_selector(sel)`、`.click(sel)`、`.type_text(sel, text)`、`.export_cookies()`、`.set_cookies(dict)`、`.close()`（`render(...)` 可一键渲染并自动关闭）。 |
| `auth` | `CredentialProvider`：`.auth_headers()`、`.cookies()`，仅从 env 或注入配置读取。 |
| `proxy` | `sanitize_headers(headers)` → 脱敏后的响应头 dict（`Authorization`/`Cookie` 等打码）。 |
| `rate_limit` / `retry` | `RateLimiter` 令牌桶 / `{"policy": RetryPolicy, "breaker": CircuitBreaker}`（HTTP 客户端内部已自动应用，一般无需手动调用）。 |

未声明的能力被访问时抛 `CapabilityNotDeclaredError`；密钥、Cookie、代理地址绝不写进代码或 `manifest.yaml`。

## 5. `Record`、`Artifact` 与 `PluginResult` 标准构造

```python
import hashlib, json, uuid
from datetime import UTC, datetime
from yggdrasil.contracts.plugin import PluginResult
from yggdrasil.contracts.record import Record

def run(task, ctx):
    resp = ctx.http.get(task.target_url, impersonate="chrome")
    # 1) Artifact：推荐直接用 artifact_writer 拿标准元数据（自动算 sha256/大小/相对 storage_uri）
    art = ctx.artifact_writer(
        resp.content, source_url=resp.url,
        content_type=resp.content_type or "application/json", http_status=resp.status_code,
    ) if resp.content else None   # 能力需声明 artifact_writer；不声明则不要访问 ctx.artifact_writer
    items = json.loads(resp.content.decode("utf-8")).get("items", [])
    now = datetime.now(UTC)
    records = []
    for rank, item in enumerate(items, 1):
        data = {"rank": rank, "title": item["title"], "url": item.get("url"), "metric_value": item.get("score")}
        records.append(Record(
            record_id=uuid.uuid4().hex,
            site_id=task.site_id,
            task_id=task.task_id,
            artifact_id=art.artifact_id if art else None,
            schema_id="rank.item", schema_version="1.0",
            entity_key=f"{task.site_id}:{item['id']}",       # 站点内稳定业务主键（去重/diff 依据）
            content_hash=hashlib.sha256(                     # 必须 64 位 sha256 hex（对规范化 data）
                json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest(),
            data=data, extracted_at=now,
        ))
    return PluginResult(
        artifacts=[art] if art else [],   # list[Artifact]：原始快照元数据
        records=records,                  # list[Record]：结构化业务记录
        next_tasks=[],                    # 可选 list[TaskSpec]：worker 自动补 parent_task_id 并去重入队
        events=[],                        # 可选 list[EventSpec]：审计事件（不触发调度）
    )
```

- **`PluginResult.artifacts` 落盘保证**：`WatchWorker` 在插件返回后自动确保 `result.artifacts` 非空时全部通过 `ArtifactStore` 落盘（幂等去重、发 `artifact_saved` 事件）。`ctx.artifact_writer` 在调用瞬间就完成原始字节写盘，因此 **full 模式即使解析出 0 条、或抓取后解析抛异常，原始 HTML/JSON 现场也已经保存在磁盘上**，不会丢现场。不要把原始字节塞 `params` 或手造无字节对应的 `storage_uri`。
- **`Record` 字段约束**：`content_hash` 必须正好 64 字符；`data` 为可 JSON 序列化的 dict；`task_id`/`site_id` 取自 `task`。`TaskSpec` 字段：`site_id, worker_type, action, target_url?, params={}, idempotency_key, priority=50`。
- **`WatchWorker` 差分语义**（离线断言基准）：查 `RecordStore.latest(site_id, entity_key)`：首次见到或 `content_hash` 变化 → 写记录 + `diff_detected` 事件（非首次变化额外派生 1 条 `graph` 任务）；hash 未变 → 静默跳过、不写库不派单。

## 6. 离线测试模板（`yggdrasil.testing` 直接复制改写）

放在 `sites/<site_id>/tests/test_<site_id>.py`。所有 HTTP（普通 httpx 与 `impersonate="chrome"`）都走内存脚本响应，零真实网络、零真实 `time.sleep()`：

```python
from pathlib import Path
import pytest
from yggdrasil.contracts.errors import CapabilityNotDeclaredError
from yggdrasil.testing import FakeHTTPTransport, make_test_context, run_watch_once

SITES_ROOT = Path(__file__).resolve().parents[2]
SITE_ID = "demo_rank"   # 改成你的站点目录名
URL = "https://example.com/api/rank"

def _page(score: int) -> bytes:
    return f'{{"items": [{{"id": "1", "title": "Item A", "score": {score}}}]}}'.encode("utf-8")

def test_direct_connector_impersonate_and_gating():
    fake = FakeHTTPTransport()
    fake.add(URL, _page(90), content_type="application/json")   # body 传 dict 会自动转 JSON 字节
    ctx = make_test_context(SITE_ID, sites_dir=SITES_ROOT, transport=fake)  # 也可传 manifest 对象
    # 直调你的 connector.run(task, ctx) 可做单测；ctx 仍严格执行 manifest 能力门控
    with pytest.raises(CapabilityNotDeclaredError):
        _ = ctx.browser   # 若 manifest 声明了 browser 则换成其他未声明能力名

def test_watch_diff_and_artifacts(tmp_path: Path):
    # 前置：站点 connector 内调用 ctx.artifact_writer 保存原始字节并放进 PluginResult.artifacts
    fake = FakeHTTPTransport()
    # FakeHTTPTransport 按 URL FIFO 消费队列，多轮测试每轮前要重新 .add 一次对应响应
    fake.add(URL, _page(90), content_type="application/json")
    r1 = run_watch_once(SITE_ID, tmp_path=tmp_path, sites_dir=SITES_ROOT, transport=fake)
    assert r1.succeeded and r1.diff_count == 1 and len(r1.records) == 1
    assert r1.artifact_paths and r1.artifact_paths[0].read_bytes() == _page(90)  # 原始快照已落盘
    assert fake.calls[0]["impersonate"] == "chrome"   # 断言走了 TLS 指纹请求
    # r1.http.calls / fake.calls 也可断言 headers / params / proxies（direct 时 proxies 为空串映射）

    # 复用同一 tmp_path 会保留 WatchWorker 差分历史；连接在每次返回前已关闭（Windows 无锁文件残留）
    fake.add(URL, _page(90), content_type="application/json")
    r2 = run_watch_once(SITE_ID, tmp_path=tmp_path, sites_dir=SITES_ROOT, transport=fake)
    assert r2.succeeded and r2.diff_count == 0 and r2.records == [] and r2.graph_tasks == []

    fake.add(URL, _page(95), content_type="application/json")
    r3 = run_watch_once(SITE_ID, tmp_path=tmp_path, sites_dir=SITES_ROOT, transport=fake)
    assert r3.succeeded and r3.diff_count == 1 and len(r3.graph_tasks) == 1
```

工具包速记：
- `FakeResponse(content, status_code=200, headers=, content_type=)`：支持 `bytes/str/dict/list`，含 `.content`、`.text`、`.json()`、`.iter_content(n)`。
- `FakeHTTPTransport()`：`.add(url, body, status_code=200, headers=, content_type=)`（别名 `.queue`）；未命中 URL 返回 404；`.calls`（别名 `.requests`）记录每次请求参数；同时兼容 `impersonate` 路径与 httpx 路径。
- `make_test_context(manifest_or_site_id, sites_dir="sites", transport=None, http_client=None, artifact_writer=None)`：返回真实 `GatedCapabilityContext`；默认 no-op sleeper 与限速参数，`artifact_writer` 默认用内存实现，不连网不睡真实时间。
- `run_watch_once(site_id, *, tmp_path, sites_dir="sites", action=None, target_url=None, params=None, transport=None, http_client=None, now=None)` → `WatchRunResult`（字段：`succeeded`、`task`、`records` 本轮落库记录、`all_records`、`diff_count` 本轮新增 diff 事件数、`graph_tasks` 本轮派生 graph 任务、`artifact_paths`）。

## 7. AST 审计放行 / 禁止清单（精确边界，不用猜）

审计由 `tests/architecture/` 对 `src/` 与 `sites/` 全量执行：

| 代码位置 | 放行 import | 严格禁止 import |
| --- | --- | --- |
| 生产插件代码（`sites/<site_id>/` 下，**排除 `tests/`**） | 纯内存/解析 stdlib（`hashlib`、`hmac`、`base64`、`re`、`json`、`urllib.parse`、`datetime`、`collections`、`math`、`uuid`、`html.parser` 等，以及非 IO 的 stdlib）、`pydantic`、`yggdrasil.contracts.*`、**同站相对导入**（`from .rank import ...`） | 网络与外部 IO：`httpx`、`curl_cffi`、`requests`、`aiohttp`、`urllib.request`、`playwright`、`selenium`、`sqlite3`、`subprocess`；内部高层包：`yggdrasil.capabilities`、`yggdrasil.storage`、`yggdrasil.runtime`、`yggdrasil.exporter`、**`yggdrasil.testing`**（含各自子模块）；其他站点目录及 `sites.*` 绝对导入 |
| 站点离线测试（`sites/<site_id>/tests/*.py`） | 上述全部 + **`yggdrasil.testing`**、`pytest`、`httpx`（构造测试请求需要时），以及测试辅助用的 `yggdrasil.capabilities` / `yggdrasil.runtime.plugin_loader` 等 | 无额外内部包限制（但不跑生产审计）；测试仍须全离线，默认 `pytest -q` 不连外网 |
| 核心层（`contracts` / `capabilities` / `storage` / `runtime`） | 各自层白名单（见 `docs/rules/10-architecture.md`） | 全部核心层均禁止 import **`yggdrasil.testing`**；`runtime` 另禁 `yggdrasil.exporter` 与静态 `sites` 导入；watch/graph/media 三个 Worker 子包互不 import |

> 注意：所有跨目录子模块引用若写成 `from yggdrasil.storage.task_store import ...` 这类带子模块路径的形式也会被前缀匹配拦截。

## 8. 拆包交付边界

`ygg-export` 只拷贝：最小 `contracts` + 核心 `storage`/`runtime`（含 `_dispatch.py` 与目标 Worker）、`manifest.capabilities` 声明的能力模块、以及 `sites/<site_id>/` 内非黑名单文件（自动带上 `rank.py`/`_common.py` 等子模块，排除 `tests/`、`__pycache__`、`.env`、`*.db`）。因为相对导入不依赖仓库根路径，按第 2 节拆分的子文件在独立交付包内可直接运行。

## 9. 长文知识库契约（`schema_id = "article.item"`）

适用于 `core-econ.org`、`psyche.co`、`learningscientists.org/blog`、`barbellmedicine.com/blog/` 等长文/教材类知识库。`Record.schema_id` 固定为 `"article.item"`，`Record.data` 标准字段：

| 字段 | 类型 | 必填/默认 | 说明 |
| --- | --- | --- | --- |
| `title` | `str` | 必填 | 文章标题 |
| `url` | `str` | 必填 | 规范化绝对 URL（去追踪参数，保留必要定位锚点） |
| `content_markdown` | `str` | 必填 | 由 `yggdrasil.capabilities.markdown.html_to_markdown` 生成的正文 Markdown |
| `domain_tag` | `str` | 必填 | `finance_econ` / `psychology` / `fitness_health` / `learning_execution` |
| `author` | `str \| None` | 必填（可为 `None`） | 作者或机构名 |
| `published_at` | `str \| None` | 必填（可为 `None`） | ISO-8601 日期或时间（UTC） |
| `section_path` | `list[str]` | 默认 `[]` | 教材目录 / 章节层级 |
| `lang` | `str` | 默认 `"en"` | 语言代码 |
| `word_count` | `int` | 默认 `0` | `count_words(content_markdown)` 结果 |
| `extra` | `dict` | 可选 | 扩展字段（来源栏目、标签、阅读时长等） |

长文知识库插件两条隔离铁律：
1. **`manifest.yaml` 的 `schedules` 必须留空（`[]`）**，避免被 `.ygg_data/` 的日常榜单定时任务（`ygg schedule run`）误触发；长文语料统一由 `scripts/run_corpus.ps1` 显式入队，其 `YGG_DATA_DIR` 固定指向独立库 `.ygg_corpus/`，与 `.ygg_data/` 物理隔离。
2. **抓取任务支持 `payload.limit` 与断点续传**：站点 action 读取 `task.params.get("limit")`（默认 5）表示单次最多发现并派生 `limit` 篇**尚未入库**的新文章（先抓 3～5 篇验货，再放开全量增量跑）；`GraphWorker` 执行 full-mode `crawl` 前会把当前站点 `entity_latest` 已锚定的 `entity_key` 列表注入内存态 `task.params["existing_entity_keys"]`（不落库），`crawl` 据此跳过旧文章。当前页已凑满 `limit` 篇新文章后必须立即停止，不得继续派生下一页 `crawl`；仅当本页因跳过旧文章导致新派生数 `< remaining_limit` 时，才把剩余配额 `remaining_limit = limit - newly_enqueued` 传给下一页 `crawl`（`remaining_limit <= 0` 立即终止）。文章 `entity_key` 使用稳定规范化 URL / 文章 id，派生文章抓取任务时使用稳定 `idempotency_key` 并依赖 `dedupe_succeeded=True` 跳过已成功文章，同时以 `entity_latest` 锚点识别既有实体，实现重复运行的断点续传与不重复入库。
3. **CLI 透传与站点过滤**：`ygg enqueue ... --payload-json '{"limit": 5}'`（别名 `--params-json`）可把任意 JSON object 写入 `task.params`；`ygg run --worker graph --site <site_id>` 仅认领该站点的任务，`scripts/run_corpus.ps1` 同时透传 `payload.limit`、按 `--site` 过滤并用充足的 `--max-tasks` 排空当前站点 `crawl + fetch_article` 链。

## 10. 数据原形（`archetype`）与单库逻辑分池（`pool`）

### 10.1 五种标准数据原形（`archetype`）

`Record.archetype` 与 `manifest.yaml` 的 `archetype` 只能取以下 5 个值之一（核心模型 `yggdrasil.contracts.archetype` 校验）：

| archetype | 含义 | 典型 schema / 场景 |
| --- | --- | --- |
| `snapshot` | 周期性快照 / 榜单 / 指标采样（同实体随版本演进） | `ranking.item`、`ranking.intraday`、`metric.tick` |
| `document` | 长文 / 教材 / 评论等以文本为主体的文档 | `article.item`、`comment.item` |
| `event` | 离散事件 / 时间点记录（公告、审计、日程） | 事件流类站点 |
| `entity` | 实体名片 / 关系图节点与边（实体知识库） | 实体图谱、作者/作品档案 |
| `asset` | 二进制原件资产（PDF / EPUB / ZIP / 脚本 / 外部 `.db` 等） | `media.file` 及附件下载 |

`manifest.yaml` 未声明 `archetype` 时，核心按通用 schema 契约推导（`ranking.*`/`metric.tick` → `snapshot`，`article.item`/`comment.item` → `document`，`media.file` → `asset`），其余回退 `snapshot`，因此旧插件无需改动即可兼容。

**`asset` 存储规范（硬约束）**：
- 二进制原件（PDF / EPUB / ZIP / 脚本 / 外部 `.db` 等）**不改写、不二次压缩**，禁止对已压缩/二进制格式再套 Zstd 或做文本转码。
- 原件按 **SHA-256 内容寻址**存入 `media/`（CAS 去重：相同 SHA-256 只保留一份物理文件）。
- `records.db` 中只存**轻量档案卡**，标准字段：`title`、`url`、`mime_type`、`file_size`、`sha256`、`local_path`（相对 POSIX 路径），以及可选的提取文本字段（如 `extracted_text`）；绝不把二进制字节塞进 `data`。

### 10.2 单库逻辑分池（`pool`）

所有结构化记录仍落在同一个 SQLite 库 `records.db` 的 `records` 表，但通过 `pool` 列做**逻辑分池**（不拆物理库、不破坏既有查询与归档）：

- `manifest.yaml` 的 `pool` 默认 `"default"`；常用约定池：`daily_ranks`（日更榜单快照）、`corpus`（长文语料）、`test_targets`（测试靶场）、`default`（其他）。
- `records` 表包含 `pool` 与 `archetype` 两列及联合查询索引 `(site_id, pool, archetype, extracted_at)`、`(pool, archetype, extracted_at)`；写入记录时 worker 自动从 manifest 落入对应值。
- 对既有旧库（无 `pool`/`archetype` 列）打开时自动执行幂等 `ALTER TABLE` 补列并按 `(site_id, schema_id)` 回填默认值（如 `ranking.item` → `daily_ranks/snapshot`，`article.item` → `corpus/document`，`target_*` → `test_targets`），**绝不删除或覆盖任何历史榜单数据**；重复打开保持幂等。

### 10.3 榜单巡检 `fetch_details` 开关

watch 类榜单插件默认 `fetch_details: false`：巡检只落 `ranking.item`（`snapshot`）记录与 `diff_detected` 事件，**严禁**再向 `graph` 队列派生 `fetch_entity` 任务。需要详情回填时，在 `manifest.yaml` 设 `fetch_details: true`，或在单个任务 `params` 中显式传 `{"fetch_details": true}`（任务 params 优先）即可恢复原有派生行为。

### 10.4 受控任务队列清理

`ygg tasks purge` 默认 `--dry-run`（仅按 `(site_id, worker_type, action, status)` 分组打印待清理条数，绝不删数据）；必须显式追加 `--apply` 才真正删除并输出实际删除数量。支持 `--status`、`--worker`、`--action`、`--site` 组合过滤。
