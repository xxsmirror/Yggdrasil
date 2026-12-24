# PLUGIN_API — 网站插件开发速查单（AI 上下文压缩版）

> 给新 AI 窗口的 1 份速查单：只读本文件即可一次写对网站插件，无需读底层源码。
> Yggdrasil 是本地优先的模块化网页采集基础设施；一个网站 = `sites/<site_id>/` 一个目录。

## 1. 新建插件（CLI 脚手架）

```powershell
ygg site new <site_id> --mode <lite|full> --worker <graph|watch|media> [--force]
```

- `site_id` 仅允许 `[a-zA-Z0-9_-]+`，拒绝路径穿越（`../`、斜杠）。
- 生成 `manifest.yaml` + `parser.py`（lite）或 `connector.py`（full）+ 离线单测骨架 `tests/test_<site_id>.py`。
- `--force` 覆盖已存在目录。

## 2. 目录结构（lite vs full）

```
sites/<site_id>/
  manifest.yaml     # 必填：声明元数据与能力
  parser.py         # lite 必填：parse(artifact, raw_bytes) -> PluginResult
  connector.py      # full 必填：run(task, ctx) -> PluginResult（full 不生成多余 parser.py）
  schema.py         # 可选：数据 schema 常量
  tests/test_<site_id>.py   # 离线单测骨架
```

- **lite**：只解析已采集好的 artifact（`Artifact` + 原始字节），适合纯静态 HTML。
- **full**：通过注入的 `ctx` 自行发起采集（网络/浏览器/代理），适合动态页 / 需登录站点。

## 3. `manifest.yaml` 完整字段

```yaml
site_id: mysite            # 必填，标识符段
name: My Site              # 必填
version: "1.0"             # 必填
mode: lite                 # 必填，lite | full
workers: [graph]           # 必填，非空数组；该站点用到的 worker
capabilities: [http]       # 声明用到的能力（未声明访问会报错）
external_bins: []          # 外部二进制（如 yt-dlp）
rate_limit:                # 必填，站点级限流
  requests_per_minute: 30
  max_concurrency: 2
default_sinks: [json]      # 默认导出槽
export:                    # 拆包交付配置
  entry_worker: graph      # 入口 worker
  entry_action: poll       # 入口 action
  default_sink: json       # 默认 sink
  extra_assets: []         # 额外随包资产
schedules: []              # 可选，定时发条规则（见下）
```

### `schedules[]` 定时发条（可选，默认空）

```yaml
schedules:
  - action: poll            # 站点自定义 action 名
    worker: graph           # watch | graph | media
    interval_seconds: 60    # 必须 >= 10
    target_url: https://...  # 可选
    params: {}              # 可选
    priority: 50            # 0..100，越小越优先
    enabled: true           # false 则跳过
```

调度器无状态：以 `bucket = int(now) // interval_seconds` 生成幂等键
`sched:{site_id}:{action}:{bucket}`，同一周期重启十次也不重复派单，跨周期自动派新单。

## 4. `ctx` 全部可用能力（仅 manifest 声明的可访问）

| 能力 | 签名 / 说明 |
| --- | --- |
| `ctx.http` | `HTTPClient`：`get(url, headers=, cookies=, params=, timeout=, impersonate=)`；`request(method, url, ...)`；`stream_get(url, headers=, cookies=, impersonate=, chunk_size=)`。`impersonate="chrome"` 走 curl_cffi TLS 指纹。返回 `HTTPResponse(url,status_code,headers,content,etag,content_type)`。 |
| `ctx.browser` | `BrowserCapability`：`open_page(url)`→`BrowserPage`；页对象 `.html/.title/.url/.responses`、`.wait_for_selector(sel)`、`.click(sel)`、`.type_text(sel,text)`、`.export_cookies()->dict`、`.set_cookies(dict)`、`.close()`。 |
| `ctx.proxy` | `sanitize_headers(headers)` 脱敏敏感头。 |
| `ctx.rate_limit` | `RateLimiter(requests_per_minute, max_concurrency)` 令牌桶 + 并发信号量。 |
| `ctx.retry` | `{"policy": RetryPolicy, "breaker": CircuitBreaker}` 指数退避 + 熔断。 |
| `ctx.auth` | `CredentialProvider`：`auth_headers()`、`cookies()`，仅从 env / 注入读取。 |
| `ctx.artifact_writer` | `artifact_writer(data: bytes, **)` 回调写 artifact（运行时注入）。 |

未声明的能力访问抛 `CapabilityNotDeclaredError`。

## 5. `PluginResult` 返回结构（纯数据，无副作用）

```python
from yggdrasil.contracts.plugin import PluginResult
PluginResult(
    artifacts=[...],   # list[Artifact]
    records=[...],     # list[Record]
    next_tasks=[...],  # list[TaskSpec] -> worker 转成 Task（带 parent_task_id 防环）
    events=[...],      # list[EventSpec]
)
```

## 6. AST 禁令与纯计算放行清单

- **严禁 import**：`httpx`/`curl_cffi`/`requests`/`urllib.request`/`aiohttp`、`playwright`/`selenium`、`sqlite3`、`subprocess`，以及 `yggdrasil.capabilities/storage/runtime/exporter` 和其它站点目录。
- **放行（纯内存 stdlib）**：`hashlib`/`hmac`/`base64`/`re`/`json`/`urllib.parse`/`datetime`/`collections`/`math`。
- 所有网络 / 浏览器 / 代理 / 外二进制访问必须走运行时注入的 `ctx`。
- `tests/architecture/` AST 审计会拦截违规 import。

## 7. 商业拆包交付（`ygg-export`）

```powershell
ygg-export <site_id> --out ./deliver/<site> --sink csv|excel|markdown|jsonl --worker <watch|graph|media> [--overwrite] [--plan-only]
```

只拷贝该站点所需的最小核心模块，绝不夹带未声明能力 / 未用 worker / 其他站点 / 敏感数据。

## 8. 核心代码示例

**lite（解析静态 artifact）**

```python
from yggdrasil.contracts.plugin import PluginResult

def parse(artifact, raw_bytes):
    import re, hashlib
    text = raw_bytes.decode("utf-8", errors="ignore")
    title = re.search(r"<title>(.*?)</title>", text, re.S)
    return PluginResult(
        records=[{
            "site_id": artifact.site_id, "task_id": artifact.task_id,
            "artifact_id": artifact.artifact_id, "schema_id": "docs.article",
            "schema_version": "1.0", "entity_key": artifact.artifact_id,
            "content_hash": hashlib.sha256(raw_bytes).hexdigest(),
            "data": {"title": title.group(1).strip() if title else ""},
        }],
    )
```

**full（经 ctx 自行采集）**

```python
from yggdrasil.contracts.plugin import PluginResult

def run(task, ctx):
    resp = ctx.http.get(task.target_url, params=task.params)
    return PluginResult(
        records=[{
            "site_id": task.site_id, "task_id": task.task_id,
            "schema_id": "docs.page", "schema_version": "1.0",
            "entity_key": resp.url, "content_hash": "",
            "data": {"url": resp.url, "status": resp.status_code},
        }],
    )
```

## 9. 日常运行

```powershell
ygg site list                              # 列出合法插件
ygg schedule run --once                    # 定时发条派单（无状态，可 cron / 循环）
ygg run --worker graph --max-tasks 50      # 执行 worker 消费任务
ygg status                                 # 任务统计 / 记录数 / 最近事件
```
