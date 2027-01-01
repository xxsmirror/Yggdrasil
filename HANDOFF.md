# Yggdrasil — Session Handoff

## Current Status
- Active Stage: **Slice 12F `ygg-export` 依赖闭包与交付物清理 + AST 架构审计加固** — **DONE（离线验证全绿：500 passed, 1 warning；ruff / docs sync --check 全绿；等待用户验收，未执行 Git 提交）**。
- Baseline: Slice 12E 基线 489 passed → 当前 500 passed（净增 11 项）；历史切片完整记录已无损归档至 `docs/archive/HANDOFF_HISTORY.md`。
- Working tree: 未提交工作树含 Slice 11B 实弹验收修复 + 11C + 12A + 12B + 12C + 12D + 12E + 12F。

## Slice 12F Completion Record（全量审计清零 4/4：H2/M9/M15）
- **1. [M15] AST 架构审计加固**：`tests/architecture/_linter.py` 修复 `ast.ImportFrom` 仅看 `node.module` 的漏洞，同时按 `base`、`f"{base}.{alias}"` 及各前缀匹配受限清单（`from urllib import request`、`from http import client`、`from yggdrasil import storage` 均命中）；`SITES_FORBIDDEN` 增补 `http.client`；`contracts`/`capabilities`/`storage`/`exporter`/`sites` 禁止 `importlib.import_module`/`__import__`/`importlib.__import__` 动态绕过（`runtime` 保留文档化 UI 惰性加载，`site_tests` 离线测试工具不受影响）；`sites` 显式白名单 `yggdrasil.capabilities.markdown`，`learning_scientists`/`barbell_medicine`/`core_econ`/`psyche` 四站长文 `_common.py` 由 `importlib` 改为标准显式 `from yggdrasil.capabilities.markdown import count_words, html_to_markdown`（业务逻辑零改动）。
- **2. [H2] 导出包真实依赖闭包与入口解耦**：`exporter/planner.py` 引入基于 AST 的 `yggdrasil.*` import 依赖闭包（模块级 + 无条件函数体导入；跳过 `if`/`try` 等条件导入与 builder 重写的 `__init__.py`），自动补齐 `_dispatch -> capabilities/retry.py`、`browser.py -> proxy.py`、corpus 站点 `capabilities/markdown.py` 及 `plugin_loader` 无条件能力导入；新增轻量化断言：闭包命中 `yggdrasil.ui`/`exporter`/`testing`/`pyarrow`/`fastapi`/`starlette`/`uvicorn` 或 `archiver`/`rollup`/`gc`/`lock`/`cli` 等文件直接抛 `SitePluginError`。`_main_template.py` 消除无条件 `HTTPClient` 导入（`HTTP_ENABLED` 按 manifest `http` 能力注入，`_build_transport` 仅 mock 模式导入 `httpx`），browser-only 站点导出可完整导入与加载入口。`pyproject.toml` 依赖改为 AST 实际第三方 import + 能力/sink 规则（`markdown.py` 纯 stdlib，无 `beautifulsoup4` 依赖；若未来引入会自动映射加入）。
- **3. [M9] 导出敏感/垃圾文件黑名单与安全覆盖**：`planner.py` 排除 `cookies.txt`/`storage_state.json`/`*.jar`/`*.log`/`*.pyo`/`*.sqlite*`/`*.db*`/`.env`/`.env.*`（保留 `.env.example`）/`.pytest_cache`/`__pycache__` 等；`builder.py` 先在同级临时目录完整构建，覆盖时校验受保护路径（拒绝仓库根、`sites/`、`src/` 及其祖先）后把旧目录改名备份、替换新树并删除旧目录，历史残留（如遗留 `cookies.txt`/废弃模块）彻底清除。
- **4. 测试与门禁**：新增 M15 单测（`from urllib import request`、`from http import client`、`importlib.import_module`、`__import__`、`importlib.__import__` 拦截；`markdown` 合法放行；`runtime` 惰性 `importlib` 放行）；H2 三类站点真导出 + 独立子进程 import/入口离线冒烟（标准榜单 `hackernews_ranks`、动态浏览器 `target_dynamic_browser` 验证 `HTTP_ENABLED=False` 与 `proxy.py`/`retry.py`、长文 `learning_scientists` 验证 `markdown.py` 执行）；M9 黑名单与二次覆盖残留清理、受保护目录拒绝覆盖测试。验证：`ruff check src sites tests` → **All checks passed!**；`ygg docs sync --check` → 两份 `[ok]`；全量 `pytest -q` → **500 passed, 1 warning**（唯一 warning 为 Starlette TestClient httpx 上游弃用提示）。红线遵守：未改动核心调度/存储引擎/UI，未提交 Git。

## Slice 12E Completion Record（全量审计清零 3/4：H5/M13/L7/L8/L9/L10）
- **1. [H5] UI 安全防护与安全默认值**：`ui/app.py` 新增本机安全中间件：`Host` 仅允许回环（`127.0.0.1`/`localhost`/`[::1]` 含端口）；所有 POST/PUT/DELETE/PATCH 强校验同源 `Origin`/`Referer`、`Content-Type: application/json`、进程级随机 `X-YGG-Token`（页面 meta 注入 + 前端 `fetchJson` 自动附带），缺失/跨站/错误均 403；`/api/actions/gc|archive`、`/api/tasks/purge` 的 `dry_run` 统一默认 `True`（仅显式 `{"dry_run": false}` 执行）；`ygg ui --host` 非 loopback 默认拒绝启动并提示风险，仅配置 `YGG_UI_AUTH_TOKEN` 后放行且校验 `Authorization: Bearer|Token`。
- **2. [M13] 真只读连接**：`ui/service.py` 与 `storage/gc.py` 只读连接先判 `.db` 存在（缺失直接返回空/跳过，绝不建库），存在时用 SQLite URI `mode=ro` + `PRAGMA query_only=ON`（无活跃 `-wal` 时加 `immutable=1` 防新建 `-shm/-wal`）；`purge_pending_tasks(dry_run=True)` 改纯只读 SQL 聚合，不再实例化 `TaskStore`。
- **3. [L7] CLI 惰性目录创建**：根回调移除无条件 `data_dir.mkdir`，仅 `enqueue`/`schedule run`/非 dry-run 维护/`ui` 等写命令按需建目录；`status` 在目录缺失时输出零统计、`tasks purge` 在库缺失时返回 0；`--help`、`docs sync --check` 与只读命令零磁盘副作用。
- **4. [L8] `site_test` 产物彻底隔离**：`runtime/site_test.py` 将 artifacts、debug 报告与临时 DB 全部放入独立临时隔离目录，移除共享产物目录前后 diff 扫描，改由 `_TrackingArtifactStore` + `worker.last_artifacts` 显式追踪返回；生产 `data_dir/artifacts` 与 `debug` 永不被写入，CLI `site test` 不再创建 `data_dir`。
- **5. [L9] 配置读取与脚本收口**：新增 `contracts/config.py` 真实读取 `YGG_LOG_LEVEL`/`YGG_DEFAULT_LEASE_TTL`/`YGG_DEFAULT_BASE_DELAY`/`YGG_DEFAULT_MAX_DELAY`（默认 60/30/3600/INFO，非法值安全回退），接入 `TaskStore`/runner/三 Worker 与 CLI `configure_logging()`；`scripts/{run_corpus,launch_ui,run_daily_collect}.ps1`（保持 UTF-8 BOM）移除硬编码 `127.0.0.1:7897`，代理仅取自环境变量或 `.env` 并在日志如实提示；`.env.example` 补齐 `YGG_UI_AUTH_TOKEN` 说明。
- **6. [L10] 搜索转义、SQL 聚合与按站实体键**：`/api/records` 的 `q` 转义 `%`/`_`/`\` 并 `LIKE ? ESCAPE '\'`；`overview` 站点健康改 SQL `GROUP BY` 全量聚合（含最新 `last_status` 窗口查询）；`RecordStore.list_entity_keys(site_id)` + `_dispatch.with_site_entity_keys` 使 Graph/Watch full 模式仅加载当前 `site_id` 的 `entity_latest` 实体键。
- **7. 测试与门禁**：新增/更新离线单测覆盖 H5/M13/L7/L8/L9/L10（跨站 Origin/Referer、缺失 JSON Content-Type、缺失/错误 CSRF、Host 校验、默认 dry_run、非 loopback 拒绝与令牌放行、空目录只读零建库、`docs sync --check`/`--help`/只读命令不建 `data_dir`、`site_test` 不写生产目录、4 项配置生效、`q="_%"` 字面搜索、>20000 行 SQL 聚合准确、Graph/Watch full 模式按站实体键）；PowerShell 解析器校验 3 个 `.ps1` 均 OK；`ruff check src sites tests` 全绿；`ygg docs sync`（两份 unchanged）与 `--check` 全绿；全量 `pytest -q` → **489 passed, 1 warning**（唯一 warning 为 Starlette TestClient httpx 上游弃用提示）。红线遵守：未改动 `exporter/` 与 `tests/architecture/_linter.py`；`ygg-export` 轻量边界与 AST 审计保持通过；未提交 Git。

## Slice 12D Completion Record（全量审计清零 2/4：H4/M4/M5/M10/M12/M14/L1/L5/L6）
- **1. [H4] 媒体下载真流式落盘**：`storage/artifact_store.py` 新增 `save_from_path`/`commit_file`：分块计算 SHA-256 与大小、校验 `expected_sha256/expected_size`，同盘 `os.replace` 原子移动、跨盘分块复制到 `.tmp` 后原子替换，支持流式 zstd 压缩；`runtime/workers/media/downloader.py` 提交阶段彻底移除 `part_path.read_bytes()`，改走 `save_from_path(..., move=True)`，内存峰值常量级。
- **2. [M4+M5+L6] MediaWorker 隔离、幂等与续传加固**：`media.py` 按 `site_id` 缓存独立 `HTTPClient` 与 `ResumableDownloader`（不再复用首个站点）；`record_id` 改为 `uuid5(NAMESPACE_URL, "yggdrasil:media:record:{site_id}:{url}:{content_hash}")` 确定性生成，重试/租约回收重跑不重复插入 `records`；`downloader.py` 续传同样解析校验 `Content-Range`/`Content-Length` 与已有偏移/总长一致性，HTTP 416 先按 `bytes */total` 核对是否已完整（哈希通过直接提交），否则清理无效 `.part` 最多回退一次从 0 重下。
- **3. [M10] `tasks purge` 防全表误删**：`TaskStore.delete_tasks` 无过滤默认抛 `ValueError`，仅显式 `allow_unfiltered=True` 放行；CLI `ygg tasks purge --apply` 无任何过滤条件时拒绝并非零退出，新增 `--all` 显式确认全量清空（须配合 `--apply`）；`docs/CLI_REFERENCE.md` 已由 `ygg docs sync` 更新。
- **4. [M14] `entity_latest` 单调与迁移原子性**：`record_store.py` upsert 增加 `WHERE excluded.extracted_at >= entity_latest.extracted_at OR 旧值为空` 守卫；旧库 `pool`/`archetype` 补列与回填包裹单一 `BEGIN IMMEDIATE ... COMMIT` 事务（失败回滚不留半迁移）。
- **5. [M12] 冷层归档与汇总加固**：`archiver.py` 新增 `validate_schema_id` 白名单校验（拒绝 `..`/`/`/`\`/冒号/非法字符，CLI `--schema` 同步生效），SQLite 游标按 `batch_size` 分块流式读取归档，稳定批次号 + `archive-pending.json` 日志使 Stage 3 删热行失败后重跑可恢复且不产生重复冷层批次；`manifest.append_batch` 按 `path` 幂等替换。`rollup.py` 月度/日度聚合均改分块流式读取；日汇总严格「写新汇总 → 原子保存 manifest → 删旧明细」，明细改写先写新路径再切换 manifest，失败回滚汇总文件与临时明细；同日桶改为 `_merge_daily_bucket` 累加样本（count 求和、min/max 包络、均值按样本加权、first/last 保留），不再 `update` 覆盖。
- **6. [L1+L5] Windows 路径与 GC 孤儿 `.part`**：`_sanitize_segment` 将 `:` 转义为 `_`、剔除首尾空格与结尾 `.`，拦截 `CON/PRN/AUX/NUL/COM1-9/LPT1-9`（含带扩展名形式）；`gc.py` 新增 `_gc_orphan_parts`，按 `StoragePolicy.orphan_part_ttl_hours`（默认 24h）冷却阈值清理 `artifacts/.parts/*.part`，活跃 `.part` 不参与快照配额淘汰，报告新增 `orphan_parts_deleted`/`orphan_part_bytes_freed` 并计入 `files_deleted`/`artifacts_bytes_freed`。
- **7. 测试与门禁**：新增/更新离线单测覆盖上述 9 项（流式提交不调用 `read_bytes`、多站点客户端隔离、重试不重复记录、416 完整提交/一次回退/不回退死循环、`Content-Range`/`Content-Length` 不一致拒绝、`tasks purge` 无过滤拒绝与 `--all --apply` 放行、乱序 `extracted_at` 不回退与迁移回滚、非法 `schema_id` 归档/rollup/CLI 拒绝、归档 Stage 3 失败重跑幂等、分批流式归档、日汇总 manifest 失败回滚与同日累加合并、月度小批次一致、Windows 保留名清洗、GC 清理超时孤儿 `.part` 保留活跃）。
  - 验证：`ruff check src sites tests` → **All checks passed!**；`python -m yggdrasil docs sync --check` → 两份 `[ok]`；全量 `pytest -q`（Conda `Yggdrasil`、`TEMP/TMP` 指向 `.tmp_pytest` + `--basetemp`）→ **476 passed, 1 warning in 168.25s**（唯一 warning 为 Starlette TestClient httpx 上游弃用提示；含 AST 架构审计与 `ygg-export` 黑盒冒烟）。
  - 红线遵守：未改动 `ui/`、`exporter/`、`tests/architecture/_linter.py`、`scripts/`；SQLite/Parquet/路径变更向后兼容；未新增模块，`ygg-export` 轻量边界与 AST 审计不受影响；未执行 `git commit`。

## Recent Slices (Summary)
- **Slice 12C（451 passed）**：运行时能力层与调度核心加固——`LeaseHeartbeat` 长任务续租与安全失败、错误分类收窄、统一脱敏截断、HTTP 凭据合并/熔断半开/流并发槽/401-403 拒收、GraphWorker 持久化插件产物、调度幂等键升级与结构化告警、markdown 迭代防爆栈、文档瘦身。
- **Slice 12B（424 passed）**：单库分池控制台改造——站点清单 `pool`/`archetype` 与默认隐藏 `test_targets`；顶部业务池胶囊 + 站点运行/体检/复制命令三件套；`/api/tasks/queue` 只读排队分布与 `/api/tasks/purge`（dry-run 默认）；入库抽检台默认 15 条、snapshot 最新批次 + 排名升序、document 正文抽屉与 asset 字段展示。
- **Slice 12A（420 passed）**：关闭 7 个榜单站隐式 `fetch_entity` 派生（`fetch_details` 默认 False）；新增 `ygg tasks purge` 默认 dry-run 队列清理 CLI；引入 5 原形 `snapshot/document/event/entity/asset` 与单库逻辑分池 `pool`（旧库幂等补列回填）；`Record`/`SiteManifest`/`RecordStore` 同步支持并按 manifest 落值。
- 更早历史（11A/11B/11C、Patch v1.3.1 及之前）详见 `docs/archive/HANDOFF_HISTORY.md`；Slice 12C 摘要见上。

## Next Plan
1. 用户本机验收 Slice 12F（全量审计 4/4 清零完成）后授权 Git 提交；`.ygg_corpus/` 补入 `.gitignore` 待用户确认。

## Quick Handoff Tips
- 本机默认 `python` 为 Conda base（未装依赖）；测试/CLI 请用 `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe -m ...`（或 `conda activate Yggdrasil`）。
- 系统 Temp 目录存在 ACL 异常：跑 `pytest` 将 `TEMP`/`TMP` 指到工作区临时目录并配 `--basetemp`（如 `.tmp_pytest`）。
- `.bat` 文件保持纯 ASCII + 第 2 行 `chcp 65001 >nul`；中文提示由 UTF-8 BOM 的 `scripts/ui_background.ps1` 输出。
- `docs/` 下 `CLI_REFERENCE.md`/`SITES_CATALOG.md` 由 `ygg docs sync` 自动生成，勿手改；改动 CLI/manifest 后必须运行 `ygg docs sync` 并确认 `--check` 通过。
