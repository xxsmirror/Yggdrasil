# Yggdrasil

本地优先、模块化的个人网页数据采集基础设施。

> **当前版本：v1.1.0**（AI 上下文压缩版）— 极简无状态定时发条 Scheduler、`ygg site new` 脚手架、AI 百行速查单 `docs/PLUGIN_API.md`。

一个 monorepo，共享底层能力，站点之间零重复样板代码。任意站点插件都可由
`exporter` 拆包成最小、可独立运行、可交付客户的 Python 包。

## 目录结构

```
src/yggdrasil/
  contracts/    # Pydantic 模型、Protocol、领域错误（叶子层）
  capabilities/ # 共享工具：http、browser、proxy、rate_limit、retry、auth
  storage/      # 持久化：task_store、artifact_store、record_store、sinks
  runtime/      # 执行：cli、plugin_loader、workers（watch、graph、media）
  exporter/     # 构建期拆包机，生成独立商业交付包
sites/          # 站点插件（一个网站 = 一个子目录）
```

## 快速上手

### 1. 激活环境并安装

```powershell
conda activate Yggdrasil
python -m pip install -e ".[all]"          # 日常全套：http + excel + lake + dev
# 也可按需只装部分组：
python -m pip install -e ".[http,excel,dev]"
```

- `[http]`：真实网络采集（`httpx` + TLS 指纹 `curl-cffi`）
- `[excel]`：Excel 导出（`openpyxl`）
- `[lake]`：存储与冷层扩展（`pyarrow>=15.0` + `zstandard>=0.22`；核心默认依赖与 `ygg-export` 均不强依赖 `pyarrow`）
- `[all]`：汇总 `http`、`excel`、`lake`、`dev`（不含重型 `browser` / `media`，需要浏览器或 yt-dlp 时再装 `.[browser]` / `.[media]`）
- `[dev]`：pytest + ruff

> 新建 Conda `Yggdrasil` 环境（Python 3.11）可直接 `conda env create -f environment.yml`。
> 换机迁移、完整「核心 vs 可选依赖对照表」与 Windows PowerShell 避坑指南见 **`docs/MIGRATION.md`**。
> 装有 `zstandard` 时，`ygg run` 默认对 HTML/JSON/XML/文本类原始快照透明压缩为 `.zst` 落盘、读取自动解压（`YGG_ARTIFACT_COMPRESS=0` 可关闭；Python 侧可用 `ArtifactStore(root, compress=True)` 显式开启；未装 `zstandard` 自动回退原样存储）。

### 2. 日常大一统用法（`ygg`）

```powershell
ygg site list                              # 列出所有合法站点插件
ygg site new <site_id> --mode lite --worker graph   # 脚手架新建站点插件
ygg site test douban_rank --save-debug     # 单站即时体检（不写正式任务队列、不受时间桶去重）
ygg enqueue <site_id> --worker graph --action fetch_page --url https://example.test/start
ygg schedule run --once                    # 定时发条派单（无状态，可 cron / 循环）
ygg run --worker graph --max-tasks 50      # 跑一个 worker（watch | graph | media）
ygg run --worker watch -c 4                # 4 线程并发跑 watch（--concurrency 4）
ygg status                                 # 查看任务统计、记录数、最近事件
ygg storage stats                          # 查看 db/lake/artifacts/media 四层占用、表行数与冷湖水位线
ygg storage gc --dry-run                   # 预演存储回收（不删任何文件或行）
ygg storage gc                             # 执行快照分级 TTL/配额淘汰、超期成功任务与事件清理及 vacuum
ygg storage archive --dry-run              # 预演冷层归档（按策略 hot_days 筛选超期 records）
ygg storage archive [--older-than-days N] [--schema SID]   # 两阶段原子归档为 Zstd Parquet + 实体名片表
ygg storage rollup [--dry-run] [--schema SID]              # 冷层降采样：月汇总 / 高频衰减日汇总并清理超期明细
```

快照留存分级：`normal`（默认，14 天 TTL）与 `diagnostic`（60 天 TTL）。当 Watch 任务执行异常或成功但解析为 0 条记录时，关联原始快照会自动升级为 `diagnostic` 保留排错现场；快照配额硬顶默认 5 GB，超限时仅按最旧优先淘汰 `normal` 快照。`RecordStore` 内置永久轻量锚点表 `entity_latest`（老库自动回填），热层 `records` 行清理归档后 Watch 差分仍不会把老条目误判为首次出现。

冷层数据湖（需 `[lake]` 组的 `pyarrow`）：`ygg storage archive` 将 `extracted_at < now - hot_days` 的热库记录先写 `.tmp` 回读校验、原子重命名为 `lake/records/schema_id=<sid>/year=<YYYY>/month=<MM>/part-*.parquet`（Zstd，`ranking.item`/`ranking.intraday` 强类型提升列并预排序），同步去重合并 `lake/entities/.../entities.parquet` 静态名片，再原子更新 `lake/manifest.json` 水位线与批次清单，最后才按精确 `record_id` 集合删除热库行（`entity_latest` 永不删除）并 `incremental_vacuum`；任一步失败热库旧行与旧 `manifest.json` 均不受影响。`ygg storage rollup` 对 `daily_lossless` 保留全部冷明细只生成月汇总，对 `high_freq_decay` 将超过 `warm_days`（默认 90 天）的完整自然日聚合为日汇总并清理已折叠明细，对 `text_archive` 跳过数值聚合。下游只读引擎 Mimir 按“`extracted_at < archived_before_utc` 扫清单内 Parquet、`>= archived_before_utc` 扫 SQLite”零遗漏零重复拼接，契约详见 **`docs/LAKE_CONTRACT.md`**。

全局选项：`--data-dir`（env `YGG_DATA_DIR`，默认 `./.ygg_data`）、`--sites-dir`（默认 `./sites`）。

`ygg run --concurrency N` / `-c N`（默认 `1`，必须 `>= 1`）：多线程并发处理任务，每个线程持有独立的
SQLite 连接与唯一 `lease_owner`；不同站点全速并发，同一站点的所有线程共享该站点 `manifest.yaml`
声明的 `requests_per_minute`、`max_concurrency` 与熔断器状态，绝不冲垮单一目标站。

### 3. 新建一个站点插件

最快方式——用脚手架一键生成合规骨架：

```powershell
ygg site new <site_id> --mode <lite|full> --worker <graph|watch|media> [--force]
```

也可在 `sites/<site_id>/` 下手动创建：

- `manifest.yaml`：声明 `site_id`、`mode`（lite/full）、可选 `proxy_mode`（`inherit` 默认 / `direct` 强制直连，忽略全局与系统代理环境变量，国内站与海外站同池并发互不干扰）、`workers`、`capabilities`、
  `rate_limit`、`export`（入口 worker/action/sink）、可选 `schedules`（定时发条）。
- `parser.py`：lite 模式解析已采集的 artifact（`parse(artifact, raw_bytes) -> PluginResult`）。
- `connector.py`（full 模式）：通过注入的 `ctx` 自行采集（`run(task, ctx) -> PluginResult`）。

所有网络 / 浏览器 / 代理访问都必须走运行时注入的 `CapabilityContext`（`ctx`），
严禁在站点里直接 import `httpx` / `sqlite3` / `subprocess` 等（AST 审计会拦截）。

`ygg site test <site_id> [action] [--action ACTION] [--save-debug]` 按真实 manifest 立即执行一次采集体检，
打印耗时、记录总数、前 5 条摘要与原始快照路径；也可在 Python 中直接调用
`yggdrasil.runtime.site_test.run_site_test(...)`（供未来 `ygg ui` 复用）。

`full` 站点声明 `artifact_writer` 能力后，可用 `art = ctx.artifact_writer(resp.content, ...)` 保存原始
HTML/JSON 快照并放入 `PluginResult(artifacts=[art], records=...)`：`WatchWorker` 会自动确保
`PluginResult.artifacts` 全部经 `ArtifactStore` 落盘（即使解析为 0 条也不丢原始现场）。

> 给 AI 窗口的“零读源码开发速查单”：`docs/PLUGIN_API.md`（≤220 行）覆盖按平台建目录 + 按 action 拆
> 子文件（`connector.py` 轻路由 + `rank.py` + `_common.py` 相对导入）、manifest 全字段（含 `proxy_mode`）、
> `Record`/`Artifact` 标准构造、可直接复制的 `yggdrasil.testing` 离线测试模板与精确 AST 放行/禁止边界。

### 4. 商业拆包交付（`ygg-export`）

把任意站点插件拆成最小、可独立安装运行的交付包：

```powershell
# 预览裁剪清单（不落盘）
ygg-export target_static_html --out ./deliver/static --sink csv --plan-only

# 真正生成独立交付包
ygg-export target_paginated_api --out ./deliver/api --sink excel --overwrite
```

生成的交付包包含精简 `pyproject.toml`、单文件 `main.py`、`.env.example`、
交付说明 `README.md` 与审计清单 `export_manifest.json`，并只拷贝该站点所需的
最小核心模块（绝不夹带未声明的 capability、未用到的 worker、其他站点或敏感数据）。

交付包内运行（完全离线可用 `--mock-file`）：

```powershell
cd ./deliver/static
pip install .
python main.py --url https://example.test/start --out result.csv --sink csv
```

### 5. 运行全量测试

```powershell
ruff check src tests
pytest -q
```

测试全离线：站点测试推荐直接使用官方离线工具包 `yggdrasil.testing`
（`FakeResponse`、`FakeHTTPTransport`、`make_test_context`、`run_watch_once`），
在 `sites/<site_id>/tests/` 内直接导入（AST 审计放行测试目录、禁止生产代码引用 `yggdrasil.testing`）。
`tests/architecture/` 是纯 stdlib AST 导入边界审计，`tests/export/` 是脱离母仓的黑盒冒烟测试。

## 设计约束

- 严格单向依赖：`contracts` ← `capabilities` ← `storage` ← `runtime` ← `sites`；
  `exporter` 是构建期工具，任何运行时层都不得 import 它。
- `runtime/` 严禁 import `exporter/`，因此拆包命令独立为 `ygg-export` 与
  `python -m yggdrasil.exporter`。
- 运行时数据（SQLite、artifact、cookies、日志）绝不进入源码包或交付包。

详见 `docs/spec.md` 与 `docs/rules/`。

