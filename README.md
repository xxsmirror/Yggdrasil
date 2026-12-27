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
pip install -e ".[http,excel,dev]"
```

- `[http]`：真实网络采集（httpx）
- `[excel]`：Excel 导出（openpyxl）
- `[dev]`：pytest + ruff

### 2. 日常大一统用法（`ygg`）

```powershell
ygg site list                              # 列出所有合法站点插件
ygg site new <site_id> --mode lite --worker graph   # 脚手架新建站点插件
ygg enqueue <site_id> --worker graph --action fetch_page --url https://example.test/start
ygg schedule run --once                    # 定时发条派单（无状态，可 cron / 循环）
ygg run --worker graph --max-tasks 50      # 跑一个 worker（watch | graph | media）
ygg run --worker watch -c 4                # 4 线程并发跑 watch（--concurrency 4）
ygg status                                 # 查看任务统计、记录数、最近事件
```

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

- `manifest.yaml`：声明 `site_id`、`mode`（lite/full）、`workers`、`capabilities`、
  `rate_limit`、`export`（入口 worker/action/sink）、可选 `schedules`（定时发条）。
- `parser.py`：lite 模式解析已采集的 artifact（`parse(artifact, raw_bytes) -> PluginResult`）。
- `connector.py`（full 模式）：通过注入的 `ctx` 自行采集（`run(task, ctx) -> PluginResult`）。

所有网络 / 浏览器 / 代理访问都必须走运行时注入的 `CapabilityContext`（`ctx`），
严禁在站点里直接 import `httpx` / `sqlite3` / `subprocess` 等（AST 审计会拦截）。

> 给 AI 窗口的“上下文压缩速查单”：`docs/PLUGIN_API.md` 覆盖新建命令、目录结构、
> manifest 全字段、`ctx` 全部能力、`PluginResult`、AST 禁令与 lite/full 示例，
> 一次写对无需读底层源码。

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

测试全离线：`httpx.MockTransport` 提供 fixtures、`tmp_path` 存放 SQLite、
显式 UTC `now` 控制时间，零真实网络、零 `time.sleep()`。`tests/architecture/`
是纯 stdlib AST 导入边界审计，`tests/export/` 是脱离母仓的黑盒冒烟测试。

## 设计约束

- 严格单向依赖：`contracts` ← `capabilities` ← `storage` ← `runtime` ← `sites`；
  `exporter` 是构建期工具，任何运行时层都不得 import 它。
- `runtime/` 严禁 import `exporter/`，因此拆包命令独立为 `ygg-export` 与
  `python -m yggdrasil.exporter`。
- 运行时数据（SQLite、artifact、cookies、日志）绝不进入源码包或交付包。

详见 `docs/spec.md` 与 `docs/rules/`。

