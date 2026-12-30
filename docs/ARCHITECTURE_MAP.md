# Yggdrasil — 跨窗口架构地图（复活卡）

> 面向新对话窗口的架构师 AI 与人类作者：先读本卡建立全局坐标，再按需点读 `HANDOFF.md` 与各专项契约。
> 项目入口规则文件为仓库根目录 `AGENTS.md`，强约束见 `docs/spec.md` 与 `docs/rules/`。

## 1. 顶层目录职责与物理隔离红线

| 路径 | 职责 | 物理隔离 / 依赖红线（`tests/architecture/` AST 强制） |
| --- | --- | --- |
| `src/yggdrasil/contracts/` | Pydantic 模型（`Task`/`Event`/`Artifact`/`Record`/`SiteManifest`/`PluginResult`）、`Protocol`、领域错误、`GatedCapabilityContext` | 叶子层：只准 stdlib + `pydantic`；禁 import 其他内部层 |
| `src/yggdrasil/capabilities/` | 共享能力：`http`（httpx + curl_cffi 指纹）、`browser`（playwright）、`proxy`、`rate_limit`、`retry`、`auth`、`markdown`（纯 stdlib HTML→Markdown，PEP 562 懒导出） | 只准 contracts + stdlib + 本能力可选依赖；重依赖必须函数内懒加载；禁碰 `storage`/`runtime` |
| `src/yggdrasil/storage/` | SQLite 热库（`task_store`/`record_store`）、快照 `artifact_store`、策略 `policy`、回收 `gc`、维护互斥锁 `lock`、冷层 `archiver`/`rollup`/`manifest`、`sinks/` | 只准 contracts + stdlib（`openpyxl`/`pyarrow`/`zstandard` 等仅限专属模块懒加载）；禁 import `capabilities`/`runtime` |
| `src/yggdrasil/runtime/` | `cli.py`（`ygg`）、`plugin_loader.py`、`scheduler.py`、`runner.py`（线程池）、`site_test.py`、`docs_sync.py`、`workers/{watch,graph,media}` + `_dispatch.py` | 禁 import `exporter`、禁静态 import `sites.*`；`watch`/`graph`/`media` 三车间互相零 import，只经 `_dispatch.py` 与任务台账协作；禁 import `yggdrasil.ui`（`ygg ui` 仅经 `importlib.import_module` 运行时懒加载） |
| `src/yggdrasil/ui/`（可选 `[ui]`） | 本地网页控制台：`service.py`（纯 Python 复用底座）、`automation.py`（`ui_settings.json` 持久化 + 后台自动采集守护线程）、`app.py`（FastAPI 薄路由 + lifespan）、`static/index.html`（米纸风单页，顶栏含定时采集开关），入口 `ygg ui` | 只准 `ui` 层 import `fastapi`/`starlette`；`contracts`/`capabilities`/`storage`/`runtime`/`exporter`/`sites` 严禁 import `yggdrasil.ui`、`fastapi`、`starlette` 及模块级 `uvicorn`（仅 `cli.py` 函数内可懒 import `uvicorn`）；`ui` 禁 import `exporter`/`testing` |
| `src/yggdrasil/exporter/` | 构建期商业拆包机（`planner.py` 最小文件/依赖清单、`builder.py` 独立包生成），入口 `ygg-export` | 任何运行态层都不得 import `exporter`；只按显式清单拷文件（不整包复制 `runtime`/`storage`） |
| `sites/` | 站点插件（1 网站 = 1 子目录；`_template` 模板、`target_*` 验收靶站、其余为真实站点） | 生产代码只准 stdlib 纯内存子集 + `yggdrasil.contracts` + 本站兄弟模块；禁 `httpx`/`sqlite3`/`subprocess`/跨站引用；一切 IO 走注入的 `ctx` |
| `.ygg_data/`（或 `YGG_DATA_DIR`）；长文语料独立库 `.ygg_corpus/` | 全部运行时数据：`tasks.db`、`records.db`、`events.db`、`artifacts/`、`lake/`、`logs/`（含 `ui.log`）、`ui_settings.json`、`ui.pid`、`debug/`；`.ygg_corpus/` 由 `scripts/run_corpus.ps1` 强制 `YGG_DATA_DIR` 指向，与 `.ygg_data/` 物理隔离 | 不入 Git（`.gitignore` 忽略）、不进交付包；测试只用 `tmp_path`，绝不写真实 `.ygg_data` |

单向依赖：`contracts` ← `capabilities` ← `storage` ← `runtime` ← `sites`（`exporter` 为离线构建工具）。核心层禁止出现特定网站业务模型。

## 2. 完整端到端数据流

1. **Schedule（只派单不执行）**：`ygg schedule run [--once]`（`runtime/scheduler.py`）读取 manifest `schedules` 中 `enabled=True` 规则，按 UTC 时间桶 `bucket = int(now.timestamp()) // interval_seconds` 生成幂等键 `sched:{site_id}:{action}:{bucket}`，`TaskStore.enqueue(dedupe_succeeded=True)` 写入 `tasks.db`。同周期重启/重复 cron 不重复派单，跨周期自动派新单；与 Worker 仅靠台账解耦。
2. **Workers 领取与执行**：`ygg run --worker <watch|graph|media> [-c N]`（`runner.py`）并发领单——`TaskStore`（SQLite WAL + `busy_timeout` + `BEGIN IMMEDIATE` + `lease_owner` 条件更新 fencing + 租约过期回收 + 指数退避 `retry_wait`/`dead_letter`）保证 **at-least-once**，调用方靠幂等键与 content_hash 消化重放。每线程独立 SQLite 连接与唯一 `lease_owner`；同站线程共享 `SiteLimiterRegistry`（令牌桶 `requests_per_minute`、信号量 `max_concurrency`、熔断器）。`lite` 由 Worker 经 `ctx.http` 抓取后调 `parser.parse(artifact, raw_bytes)`；`full` 调 `connector.run(task, ctx)`（`ctx` 按 `capabilities` 严格门控，未声明能力抛 `CapabilityNotDeclaredError`）。
3. **快照、差分与跨车间派单**：原始字节经 `ctx.artifact_writer`（声明 `artifact_writer` 能力时）及 `persist_plugin_artifacts` 写入 `ArtifactStore`（`<site_id>/<YYYY-MM-DD>/<sha[:2]>/<id>.<ext>`，`storage_uri` 恒为相对 POSIX 路径）并发 `artifact_saved` 事件。Watch 比对锚点 `content_hash`：仅首次或真实变更写 `records`、发 `diff_detected` 事件并派生 `graph` 任务（键含 `content_hash`）；Graph 抓详情/分页并通过 `next_tasks` 派生后续任务（带 `parent_task_id`，`dedupe_succeeded=True` 防环）；Media 用 `Range` 流式续传 `.parts/<task_id>.part`、校验字节数与 SHA-256 后落 `Artifact`/`media.file`。`Event` 仅作只读审计/遥测，**绝不触发任务**。
4. **SQLite 热库**：`records.db` 内 `records`（版本历史，`ON CONFLICT(record_id)` 幂等覆盖）+ `entity_latest`（永久锚点）同事务 upsert；另有 `tasks.db`（任务状态机）与 `events.db`（审计日志）。`storage gc` 只清理超期 `succeeded` 任务、`events` 与超期/超配额快照（`normal` 默认 14 天，`diagnostic` 60 天，总配额 5 GiB 内只淘汰 `normal`）。
5. **Parquet 冷湖 + `manifest.json` 水位线**：`ygg storage archive`（`storage/archiver.py`）筛 `extracted_at < now - hot_days`，按业务键预排序写 Zstd Parquet 到 `lake/records/schema_id=<sid>/year=<YYYY>/month=<MM>/part-*.parquet`，同步合并实体名片 `lake/entities/schema_id=<sid>/site_id=<site_id>/entities.parquet`。严格三阶段顺序：① 写 `.tmp` → `pq.read_table` 回读校验行数 → `os.replace` 正式文件与名片；② 原子替换 `lake/manifest.json`（登记批次 `path/sha256/rows`、推进 `watermarks[sid].archived_before_utc`，只增不减）；③ 按精确 `record_id` 单事务删热行（**绝不删 `entity_latest`**）并 vacuum。前两阶段任何失败均不删热数据、不改旧清单。随后 `ygg storage rollup`（`storage/rollup.py`）生成 `lake/rollups/` 月/日汇总并清理已折叠明细。
6. **Mimir 只读消费**：下游 Mimir（DuckDB + SQLite FTS5）严格只读，以 `lake/manifest.json` 为唯一权威清单枚举冷层 Parquet（**禁止 glob 未提交孤儿文件**），按 `extracted_at < archived_before_utc` 扫冷湖、`>= archived_before_utc` 扫 SQLite 热库拼接，保证零遗漏零重复（详见 `docs/LAKE_CONTRACT.md`）。

## 3. 关键架构决策与反直觉避坑录

- **平台目录 + action 子文件**：真实站按平台建 `sites/<platform>/`，`connector.py` 只做 `action` 轻路由，业务拆到 `rank.py` 等子文件与 `_common.py`，用标准相对导入（loader 合成包 `_ygg_site_<site_id>` 支持相对导入；导出包同样支持）。`full` 模式 `parser.py` 可缺省（`parser=None`），`lite` 必须有 `parser.py`。离线测试官方工具包 `yggdrasil.testing` **只准在 `sites/*/tests/` 使用**，生产代码 import 会被 AST 拦截。
- **国内直连 `proxy_mode: direct`**：`manifest.proxy_mode` 默认 `inherit`（读 `YGG_HTTP_PROXY`/`YGG_HTTPS_PROXY`）；设 `direct`（如豆瓣/B站/微信读书）时 `HTTPClient` 强制 `trust_env=False`、清空 mounts，并给 curl_cffi 传空代理，彻底绕过系统/环境代理，国内直连与海外代理站同池并发互不干扰。
- **`ArtifactStore` 裸调与 CLI 压缩分离**：直接 `ArtifactStore(root)` 默认 `compress=False`（不生成 `.zst`），因为 `testing.py` 与站点测试会直接对 `pathlib.Path` 调 `.read_bytes()` 断言原始字节；生产 `ygg run` CLI 在 `run_worker_pool` 作用域内 `setdefault("YGG_ARTIFACT_COMPRESS", "1")` 并 `try/finally` 恢复环境变量（显式 `0` 可关）。压缩开启时仅文本类落 `.zst`（媒体/已压缩格式跳过），`content_hash`/`byte_size` 永远对应原始未压缩字节，`read_bytes()` 透明解压。Watch 异常或成功但 0 条记录会把相关快照升级为 `diagnostic` 保留排错现场。
- **`pyarrow` 延迟导入保护 `ygg-export` 轻量化边界**：`archiver.py`/`rollup.py` 只在 `_require_pyarrow()` 函数内 import `pyarrow`（缺包时报含 `pip install -e ".[lake]"` 的 `RuntimeError`）；`storage/__init__.py` 不导出冷层符号以免拖累最小拷贝；`exporter/planner.py` 按白名单精确拷贝文件与依赖（只拷用到的 1 个 Worker、声明的 capability、最小 `storage`/`runtime` 文件），因此 `cli.py`、`docs_sync.py`、`archiver.py`、`rollup.py` 与任何 `.ygg_data`/`.env`/cookies 都不会进入交付包。核心 `dependencies` 仅 `pydantic`/`pyyaml`/`typer`。
- **`entity_latest` 防热库清理误报**：`RecordStore.save()` 同事务 upsert `entity_latest`（老库首开在 `BEGIN IMMEDIATE` 内一次性窗口函数回填，重开不覆盖）；归档与 GC 只删 `records` 历史行、永不删锚点。`WatchWorker._save_with_diff` 优先读 `latest_anchor`：热行被归档后同内容重现不会误报 `first_seen`、也不会重复派生 graph 任务，真实变更仍正常发差分。
- **非完整自然日 Rollup 保护**：`high_freq_decay`（`ranking.intraday`/`metric.tick`）只聚合 `warm_days`（默认 90 天）之前的**完整 UTC 自然日**，跨水位线的不完整日保留在明细中不折叠；写日汇总桶后先回读校验各桶 `sample_count` 与明细一致，再重写/删除明细，最后原子更新 `manifest.json`。`daily_lossless`（`ranking.item`）冷明细永不折叠、只全量重建月汇总；`text_archive`（评论/文章）跳过数值聚合（绝不对文本求均值）。汇总忽略 None，`first/last_metric` 取按 `(extracted_at, record_id)` 排序的首/末非 None `metric_value`。
- **CLI / 环境其他易踩点**：`ygg run` 默认最多跑 `max_tasks=1000` 条并在队列排空时退出（`--once` 只领 1 条）；`--concurrency` 是多线程而非多进程；Windows 下 `ygg run` 失败或异常会走 `mark_failed_safe` 保留错误分类（404/未声明能力/契约违约为不可重试直接 `dead_letter`）。`pyproject.toml` 已显式固定 ruff 规则 `E4,E7,E9,F` 防新版 ruff 误报存量 `sites/`；`docs/` 两份表格由 `ygg docs sync` 自动生成，手改会被防漂移测试拦下。
- **可选本地控制台 `ygg ui` 隔离与只读边界**：`[ui]` 组仅含 `fastapi`/`uvicorn`（纳入 `[all]`，核心 `dependencies` 不变）；`cli.py` 用 `importlib.import_module("yggdrasil.ui.app")` 避开 AST `Import/ImportFrom` 静态扫描从而可全层禁 `yggdrasil.ui` 静态/函数 import，未装 `[ui]` 时捕获 `ImportError` 输出 `python -m pip install -e ".[ui]"` 并退出码 1。`/api/records`、`/api/tasks` 只读打开已存在的 DB（`PRAGMA query_only = ON` + `busy_timeout`，绝不建库、不留 `-wal/-shm`）；`service.test_site` 走 `run_site_test` 临时隔离库（快照落 `<data_dir>/artifacts`）；`run_collect_once` 用非阻塞 `threading.Lock` 防并发重入并复用 `scheduler_tick` + `run_worker_pool("watch", concurrency=4)`；GC/归档支持 `dry_run`（归档懒加载 `archiver`，缺 `pyarrow` 返回 `.[lake]` 提示）。
- **维护互斥锁、真实重试退避与自动维护默认关闭（Patch v1.3.1）**：`storage/lock.py`（纯 stdlib）提供 `maintenance_lock(data_dir)`：按目录进程内 `threading.Lock` + `<data_dir>/.maintenance.lock` 1 字节非阻塞文件锁（Windows `msvcrt.locking(LK_NBLCK)` 注意解锁前 `lseek(0)`，POSIX `fcntl.flock(LOCK_EX|LOCK_NB)`），进程退出/崩溃由 OS 自动释放，**锁文件永不 unlink**；撞锁立即抛 `MaintenanceLockError`（“数据目录正有其他存储维护任务在运行，请稍后再试”）。`archive`/`rollup`/`gc` 仅 `dry_run=False` 加锁（`dry_run=True` 只读预演免锁）；UI `/api/actions/gc|archive` 撞锁返回 **409**，后台自动维护撞锁记日志跳过且不消耗当天名额，CLI 打印提示退出码 1。`ygg-export` 最小拷贝白名单不含 `lock.py`/`gc.py`，`storage/__init__.py`/`record_store.py`/`artifact_store.py`/`_dispatch.py` 严禁 import `lock`/`pyarrow`。`RetryPolicy` 默认 `sleeper=time.sleep`（生产真实指数退避），测试与 `testing.py` 必须显式注入 no-op sleeper。UI 新配置 `auto_maintenance_enabled` 默认 `False`（`auto_collect_enabled` 仍默认 `True`），已有 `ui_settings.json` 中手动设为 `true` 的本地配置原样尊重不覆写。
- **UI 内置定时守护、PID 与 Windows 无黑框脚本**：lifespan 启停 `AutoCollectDaemon`（`automation.py`，纯 Python）：自动采集默认开启、首检延迟约 60s、间隔 `check_interval_minutes`（默认 30），复用 `run_collect_once`（时间桶天然去重）并在手动开启 `auto_maintenance_enabled` 时每天最多一次 `archive + gc`（`last_maintenance_at` 落盘防重启重跑）。`.ygg_data/ui_settings.json` 原子写（`.tmp` + `os.replace`），接口为 `GET/POST /api/settings`、`GET /api/health`（含 `pid`）、`POST /api/system/shutdown`（置 `app.state.uvicorn_server.should_exit = True` 走 uvicorn 优雅关停，非强杀）。`cli.py` 用 `uvicorn.Config`/`Server` 懒加载，启动前预检 `/api/health` 防同端口重复实例，写/清 `ui.pid` 并在函数内加载 `.env` 默认值。双击入口 `scripts/{start,stop,toggle}_*.bat` 保持纯 ASCII + `chcp 65001 >nul`（规避 cmd.exe UTF-8 多字节偏移丢字节坑），转调 UTF-8 BOM 的 `ui_background.ps1`：用 `cmd /d /c` 隐藏窗口把 `pythonw.exe -m yggdrasil ... ui --no-browser` 的 stdout/stderr 合并重定向到 `logs/ui.log`；自启 `.lnk` 直指 `pythonw.exe`、工作目录仓库根目录（无黑框不弹浏览器）；PID 兜底杀进程前校验进程名为 python/pythonw 且命令行含 `yggdrasil` 防误杀。旧 `launch_ui.ps1` / `create_desktop_shortcut.ps1`（UTF-8 BOM、前台窗口日志）与 `run_daily_collect.ps1` / `install_scheduled_task.ps1` 均保留作可选高级方案。
- **长文语料底座与 `.ygg_corpus` 物理隔离（Slice 11A）**：`capabilities/markdown.py` 纯 stdlib（`html.parser` + `urllib.parse`，不增核心依赖）提供 `html_to_markdown`（噪声节点剔除、`content_selector`→`article`→`main`→`body` 回退、h1~h6/嵌套列表/引用块/代码块/表格/绝对化链接、MathJax/KaTeX 与 `$...$`/`$$...$$` 公式保护）与 `count_words`（英文按词 + CJK 逐字）；`capabilities/__init__.py` 用 PEP 562 懒导出，markdown 不进 `ygg-export` 白名单。长文库统一 `schema_id="article.item"`（`storage/policy.py` 已绑定 `text_archive`），契约与“`schedules: []` + `payload.limit` 断点续传”两条铁律固化在 `docs/PLUGIN_API.md` 第 9 节；`scripts/run_corpus.ps1`（UTF-8 BOM）强制 `YGG_DATA_DIR=.ygg_corpus`、加载 `.env` 并默认代理 `http://127.0.0.1:7897`。注意当前 `ygg enqueue` 尚未暴露 `--payload-json`（脚本暂以 `run --max-tasks -Limit` 风控），且 `.gitignore` 仅忽略 `.ygg_data/`，`.ygg_corpus/` 待用户授权后补入。

## 4. 项目文档导航表

| 场景 | 文档 |
| --- | --- |
| 新窗口快速恢复全局架构（本卡） | `docs/ARCHITECTURE_MAP.md` |
| 当前切片进度、验收记录与下一步 | `HANDOFF.md` |
| 协议、Task 状态机、Baseline A–D 单一事实源 | `docs/spec.md` |
| 架构分层 / 编码 / 测试 / 安全硬规则 | `docs/rules/`（`10-architecture.md` 等） |
| 扩站、写 lite/full 插件、`ctx` 能力、`yggdrasil.testing` 模板、`article.item` 长文契约 | `docs/PLUGIN_API.md`（速查单） |
| 下游（Mimir / DuckDB）接冷湖与水位线契约 | `docs/LAKE_CONTRACT.md` |
| 换机迁移、可选依赖组、PowerShell 避坑与 Windows 定时任务 | `docs/MIGRATION.md` |
| 全部 `ygg` 命令、子命令、参数、选项（自动生成，勿手改） | `docs/CLI_REFERENCE.md` |
| 全部站点限速/代理/定时计划与三档存储策略（自动生成） | `docs/SITES_CATALOG.md` |
| 人类快速上手入口 | `README.md` |
| 仓库入口规则文件（AI 必读顺序） | `AGENTS.md` |
