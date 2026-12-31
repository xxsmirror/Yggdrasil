# Yggdrasil — Historical Handoff Archive

> 本文件无损归档自 `HANDOFF.md`（Slice 12C 收尾前的完整历史记录）。当前进度与下一步请查看根目录 `HANDOFF.md`。

---
# Yggdrasil — Session Handoff

## Current Status
- Active Stage: **Slice 12B 单库分池控制台改造（采集车间操作台 + 零记忆 CLI 命令复制 + 按原形自适应抽检）** — **DONE（离线验证全绿：424 passed；等待用户本机打开浏览器验收，未执行 Git 提交）**。
- Completed: Stage 1–6B 全部完成并打标（v1.0.0 / v1.0.1 / v1.1.0）；Slice 7–10C 均已提交（最新 `1d4c61a`）；Slice 11B 已提交 `151a13d`；当前未提交工作树含 Slice 11B 实弹验收修复 + Slice 11C + Slice 12A + Slice 12B。

## Slice 12B Completion Record（单库分池控制台改造：采集车间操作台 + 零记忆命令复制 + 自适应抽检）
- **1. 顶部业务池导航与队列健康透视**
  - `ui/service.py` 的 `list_sites(sites_dir, include_test_targets=False)` 新增 `pool`（含 `target_*` 回退 `test_targets`）、`archetype`（`manifest.archetype_for()`）、`fetch_details`、`action_workers`、`action_urls`、`export_entry_worker`；默认过滤 `pool == "test_targets"`，`/api/sites?include_test_targets=true` 按需展开；`overview` 仍聚合全部站点（含测试靶场）供业务池胶囊与健康透视使用。
  - 前端顶部新增业务池胶囊（`全部业务` + 动态汇总池如 `daily_ranks`/`corpus`），站点列表按选中池过滤；标题旁提供默认不勾选的「显示测试站点」开关。保留原定时采集与维护操作；任务概况旁新增「查看排队分布」折叠区，展示按 `site_id / worker_type / action` 分组的 `pending` 计数。
  - 后端新增只读 `GET /api/tasks/queue`（`queue_pending_groups`）与 `POST /api/tasks/purge`（`purge_pending_tasks`，仅允许清理 `pending`，`dry_run` 缺省 `True`）；前端采用「预览（dry-run）→ 二次确认执行（apply）」受控流程。
- **2. 站点列表操作台「三件套」**
  - 每行展示 `site_id`、业务池、`archetype` 标签、代理策略、限速与最近健康状态。
  - 「运行」：`POST /api/sites/{site_id}/run` 由 `start_site_run` 复用 `resolve_action_target` + 安全 `TaskStore.enqueue`（`ui-run:{site}:{action}:{uuid}` 幂等键），守护线程执行 `run_worker_pool(..., site_id=site_id, concurrency=1, max_tasks=1000)`，不阻塞 HTTP 请求且同站点运行中防重复触发；`limit`（1~200）校验后写入 `task.params`，前端对 `archetype == "document"`（或含 `crawl`）站点提供紧凑数字输入框（默认 5）；`GET /api/sites/runs` 供前端轮询状态并自动刷新。
  - 「体检」保留原隔离试跑与动作选择；「复制命令」一键复制（含剪贴板降级选中文本与行下展开文本框）标准 `ygg enqueue ... [--payload-json '{"limit": N}']` + `ygg run --worker ... --site ... --max-tasks 1000` 命令。
- **3. 入库抽检台（瘦身 + 排序修复 + 按原形自适应）**
  - 默认条数 50 → 15（下拉 15/30/50/100）；`#records-scroll` 固定 `max-height:460px; overflow-y:auto` + 吸顶表头，并提供「折叠 / 展开」切换。
  - `/api/records` 支持 `pool`/`archetype`/`site_id`/`board`/`q` 筛选并返回 `pools`/`archetypes` 选项及记录元数据；排序修复：`snapshot` 按 `extracted_at DESC`（最新批次）+ 同站同榜 `rank ASC`（缺失 `rank` 排末尾），其他原形按入库时间降序；旧库缺 `pool`/`archetype` 列时用 SQL 回退表达式兼容只读打开。
  - 新增只读 `GET /api/records/{record_id}` 返回完整记录（含 `content_markdown`）；前端按当前数据原形自适应渲染：`snapshot` 紧凑榜单表；`document` 长文表（标题/领域/词数/发布日期/来源），点击行打开右侧抽屉预览清洗后 Markdown；`event`/`entity` 通用表；`asset` 展示 `mime_type`/`file_size`/`sha256` 前 12 位/`local_path`/是否有提取文本。
- **4. 测试与验证**
  - 更新 `tests/ui/test_ui_app.py`：新增 4 项覆盖 `/api/sites` 的 pool/archetype 与 `test_targets` 过滤、records 的 pool/archetype 筛选与 snapshot 排名升序 + document 详情预览、单站运行接口 `limit` 透传/按站隔离/非阻塞/防重入、队列预览与清理 `dry_run` 保护；既有 UI 标签与默认值断言同步更新。零真实网络请求。
  - `ruff check src sites tests` → **All checks passed!**；`python -m yggdrasil docs sync --check` → 两份自动文档均 `[ok]`；全量 `pytest -q`（Conda `Yggdrasil`、工作区 `.tmp_pytest` TEMP/`--basetemp`）→ **424 passed, 1 warning in 153.51s**（Slice 12A 基线 420，净增 4 项；唯一 warning 仍为 Starlette TestClient httpx 上游弃用提示；含 AST 架构审计与 `ygg-export` 黑盒冒烟）；node 语法检查前端内联脚本通过。
  - 红线遵守：仅改动 `src/yggdrasil/ui/**`、`tests/ui/test_ui_app.py`、`docs/ARCHITECTURE_MAP.md`、`HANDOFF.md`；零触碰 `sites/`、`.ygg_corpus/`、`scripts/run_corpus.ps1`、`ygg-export` 边界；未执行 `git commit`。
- **5. 用户本机浏览器验收建议**
  1. 激活 Conda `Yggdrasil` 后运行 `ygg ui`（或双击 `scripts/start_ygg.bat`），确认顶部业务池胶囊、默认隐藏 `target_*` 与「显示测试站点」开关。
  2. 在站点列表点「复制命令」核对当前 action 与 `limit`；对长文站（`.ygg_corpus` 需在对应 data-dir 下启动）尝试「运行」与 `limit` 输入，确认页面不卡顿、重复点击被拦截。
  3. 展开「查看排队分布」执行一次预览（不删）再确认清理；在入库抽检台切换业务池/数据原形，检查 snapshot 排名顺序、document 行点击正文抽屉与 asset 字段展示。
- Quick handoff tip for next window：本机 `python` 默认指向 Conda base（未装依赖），运行测试/CLI 请用 `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe -m ...`（或先激活 `conda activate Yggdrasil`）；本机系统 Temp 目录存在 ACL 异常，跑 `pytest` 建议将 `TEMP`/`TMP` 指到工作区临时目录并配 `--basetemp`（如 `.tmp_pytest`）。`.bat` 文件已存为 **纯 ASCII + 第 2 行 `chcp 65001 >nul`**（规避 cmd.exe UTF-8 多字节偏移截断命令的实测坑），中文提示由 UTF-8 BOM 的 `scripts/ui_background.ps1` 输出；修改中文 `.bat` 时切勿直接塞多字节中文行。

## Slice 12A Completion Record（核心架构止血与元模型升级：关闭榜单隐式详情派生 + 队列清理 CLI + 5 原形/单库分池）
- **1. 切断 7 个榜单站僵尸 `fetch_entity` 派生（止血）**
  - `contracts/plugin.py` 的 `SiteManifest` 新增 `fetch_details: bool = False`；`runtime/workers/watch/watch.py` 新增 `_fetch_details_enabled(manifest, task)`（任务 `params.fetch_details` 优先，否则取 manifest，默认 False）。`_save_with_diff` 仅在 `derive_graph=True`（即显式开启）时派生 graph `fetch_entity` 任务，默认只落 `ranking.item` 与 `diff_detected` 事件。
  - 7 个日更榜单 manifest（`bangumi_rank`/`bilibili`/`douban_rank`/`github_trending`/`hackernews_ranks`/`steam`/`weread`）均显式声明 `fetch_details: false`、`pool: daily_ranks`、`archetype: snapshot`；`target_paginated_api` 显式 `fetch_details: true` 保留靶场 watch→graph 行为。
- **2. 受控任务队列清理 CLI（清 1,465 条历史积压）**
  - `storage/task_store.py` 新增 `TaskPurgeGroup`、`count_purge_groups(...)`（按 `(site_id, worker_type, action, status)` 分组统计）与 `delete_tasks(...)`（`BEGIN IMMEDIATE` 原子删除并返回实际删除数）。
  - `runtime/cli.py` 新增 `ygg tasks purge [--status] [--worker] [--action] [--site] [--apply]`：**默认 dry-run** 只打印分组统计与 total matched，绝不删数据；必须显式 `--apply` 才删除并输出 `deleted N task(s)`。
- **3. 5 种 `archetype` 与单库逻辑分池 `pool`**
  - 新增 `contracts/archetype.py`：标准原形 `snapshot`/`document`/`event`/`entity`/`asset`，默认 pool `"default"`；提供 `resolve_archetype`/`resolve_pool`（schema 契约推导 + `target_*` → `test_targets` 规则，兼容未声明旧插件）。
  - `contracts/record.py` 的 `Record` 新增可选 `pool`/`archetype` 字段；`SiteManifest` 新增 `pool: str = "default"`、`archetype`（5 值校验）与 `archetype_for(schema_id)`。
  - 长文四站（`learning_scientists`/`barbell_medicine`/`psyche`/`core_econ`）声明 `pool: corpus`、`archetype: document`；4 个 `target_*` 靶场声明 `pool: test_targets`、`archetype: snapshot`；`_template` 声明默认值。
  - `storage/record_store.py`：`records` 表新增 `pool`/`archetype` 列与联合索引 `idx_records_site_pool_archetype`、`idx_records_pool_archetype`；打开旧库时在**建索引之前**幂等 `ALTER TABLE` 补列并按 `(site_id, schema_id)` 回填默认值（`ranking.item`→`daily_ranks/snapshot`、`article.item`→`corpus/document`、`target_*`→`test_targets`），重复打开不覆盖显式值、不丢任何历史行；`save()` 支持显式 `pool`/`archetype` 参数或自动按 schema/site 推导落值。Watch/Graph/Media 三个 worker 写入时自动从 manifest 落入对应值。
- **4. 契约文档与自动文档**
  - `docs/PLUGIN_API.md` 新增第 10 节：5 种 `archetype` 定义、`asset` 存储规范（PDF/EPUB/ZIP/脚本/外部 `.db` 原件不改写、不二次压缩、按 SHA-256 存入 `media/` CAS 去重，`records.db` 仅存 `title`/`url`/`mime_type`/`file_size`/`sha256`/`local_path` 与可选提取文本）、单库逻辑分池规范、`fetch_details` 开关与 `tasks purge` 用法；第 1/3 节同步 manifest 新字段与命令。
  - `runtime/docs_sync.py` 的 `SITES_CATALOG.md` 表格新增 `pool` 与 `archetype` 列；已运行 `ygg docs sync` 并确认 `ygg docs sync --check` 两份 `[ok]`。
- **5. 测试与验证**
  - 新增 `tests/contracts/test_archetype.py`（5 项：5 原形/默认值/显式声明/非法拒绝/解析回退）、`tests/storage/test_record_store_metadata.py`（3 项：写入落值、旧库无列幂等迁移与数据完整保留、重开不覆盖显式值）、`tests/runtime/test_tasks_purge.py`（2 项：dry-run 不删、apply 精准过滤）、`tests/runtime/test_fetch_details.py`（2 项：7 榜单 manifest 声明 + 7 站行为默认 0 派生/`fetch_details=True` 恢复派生并校验落库 pool/archetype）。
  - 更新既有测试：`sites/{weread,bilibili,steam,douban_rank}` 榜单 diff 断言改为默认 0 派生并新增显式 `fetch_details=True` 轮次；`tests/test_testing_toolkit.py` 与 `tests/storage/test_entity_latest.py` 的临时 watch manifest 补 `fetch_details: true` 保持原派生断言；`tests/runtime/test_docs_sync.py` 增加目录 `pool`/`archetype` 列断言。
  - `ruff check src sites tests` → **All checks passed!**；`ygg docs sync` 已更新 `CLI_REFERENCE.md`/`SITES_CATALOG.md` 且 `--check` 全 `[ok]`；全量 `pytest -q`（Conda `Yggdrasil`、工作区 `.tmp_pytest` TEMP/`--basetemp`）→ **420 passed, 1 warning in 134.43s**（Slice 11C 基线 409，净增 11 项；唯一 warning 仍为 Starlette TestClient httpx 上游弃用提示；含 AST 架构审计与 `ygg-export` 黑盒冒烟）。
  - 红线遵守：零触碰 `.ygg_corpus/` 与 `scripts/run_corpus.ps1`；零改动 `src/yggdrasil/ui/`；未提交 Git。
- **6. 用户本机清理积压与验收建议**
  1. 先只读预览：`ygg tasks purge --status pending --worker graph --action fetch_entity`（默认 dry-run，仅打印分组统计，不删数据）。
  2. 确认分组与数量无误后执行：`ygg tasks purge --status pending --worker graph --action fetch_entity --apply`（输出实际删除数量；可按 `--site <site_id>` 分批清理）。
  3. 打开既有 `.ygg_data/records.db` 跑一次 `ygg storage stats` 或 `ygg status`，确认旧榜单数据完整且 `records` 表已平滑出现 `pool`/`archetype`；验收满意后再明确授权 Git 提交。

## Slice 11C Completion Record（长文最后两站：`psyche` 与 `core_econ` + 固定新站接入模板）
- **1. 实弹探路结论（Conda `Yggdrasil` + 代理 `http://127.0.0.1:7897`）**
  - `psyche.co`：主 Sitemap `https://assets.psyche.co/sitemaps/psyche/main.xml` 可用（约 2070 条 URL，服务端 gzip；含 `/guides/` 307、`/ideas/` 983、`/videos/` 383 及根页/短记等），站点为 Next.js 服务端渲染 HTML，无需解析 `__NEXT_DATA__`。按路径过滤 `psyche.co/(guides|ideas)/<slug>`（恰好两段），自然排除纯视频 `Films`/`/videos/`、根页与短记；页面无正文容器或词数 `< 100` 返回跳过事件。正文容器：Guides 因多个 `div.article-content` 分段，须用 `div#guide-content div.group` 整包；Ideas 用 `div.article-content`（排除 `figure.ld-newsletter-block-wrapper`、`div.mt-10`、`div.flex.flex-wrap.gap-x-6` 营销/分享/标签条）。元数据取 JSON-LD `Article`（`headline`/`author`/`datePublished`）与 `BreadcrumbList`（Guides/Heal/Anxiety），标题优先页面 `<h1>`。
  - `core-econ.org`：`https://www.core-econ.org/the-economy/...` 301 跳转至 `https://books.core-econ.org/the-economy/...`（`HTTPClient` 不自动跟随重定向，故插件直接用 `books.core-econ.org` 并把 `www/core-econ.org` 规范化为 books 主机）。教材目录用两份 Contents 页 `.../microeconomics/0-3-contents.html` 与 `.../macroeconomics/0-3-contents.html`，解析嵌套 `ol.toc-list`：`li.toc-entry-title` 的 `span.toc-entry-text` 为单元标题（`1—...` 归一为 `Unit 1: ...`），其子 `ol.toc-list` 内每个 `<a>` 为带编号章节；只收编号单元节（Micro 148 + Macro 143 = 291 节），跳过前言/附录/术语表/索引等顶层 frontmatter/endmatter 与片段重复。`section_path = [ "The Economy 2.0: Microeconomics|Macroeconomics", "Unit N: ..." ]`。正文 `div.content`，排除 `h1`（单元页眉）、`div.box.citation`（How to cite）、`div.chapter-opener-wrapper`、`div.figure-buttons`/`span.figure-download`、`div.video`；公式为原始 TeX `\(...\)`（行内）与 `\[...\]`（含多行 `\begin{align*}`），定义框为 `dl.definition > dt.definition-term / dd.definition-description`，表格为 `<table>`，元数据取 `h2` 章节标题、`meta property="esdate"`（2023-01-26）与 `eslang`，作者固定 `The CORE Team`。
  - 真实裁剪/脱敏样本已落盘：`sites/psyche/tests/fixtures/{sitemap_sample.xml,article_guide.html,article_idea.html}`（真实 Sitemap 子集含 roots/videos/6 guides/6 ideas；正文保留 `#guide-content`、`article-content`、Newsletter/分享噪声与 JSON-LD）；`sites/core_econ/tests/fixtures/{microeconomics_contents.html,macroeconomics_contents.html,article_feasible_set.html,article_production.html}`（真实 TOC 结构与含公式/定义框/表格的章节正文，保留 masthead/页脚噪声）。
- **2. `markdown.py` 最小修复（真实页面暴露的提取缺陷）**
  - 扩展 `_MATH_SPAN_RE` 支持原始 TeX 分隔符 `\(...\)` 与 `\[...\]`（负向后行断言避开 `\\[..]` 换行间距），并在 `_collapse_ws_preserving_math` 中将其规范为 `$...$` / `$$\n...\n$$`，保留 `align*` 多行换行与 `&` 对齐符。
  - 为 `<dt>` 增加术语加粗渲染（`**term**`），保住 `<dl class="definition">` 术语与释义的配对结构；既有 12 项 markdown 能力测试零回归。
- **3. 两个独立长文站点插件（均新增，严格复用 11B 调度规矩）**
  - `sites/psyche/`：`site_id=psyche`、`domain_tag=psychology`、`mode=full`、`proxy_mode=inherit`、rpm 12 / max_concurrency 1、`schedules: []`；入口 `crawl`（Sitemap 发现，`limit` 默认 5，按 `entity_latest` 注入的 `existing_entity_keys` 跳过旧文，凑满 `limit` 即止、不留翻页尾巴，仅配额未满时带 `remaining_limit` 派生 continuation `crawl`），`fetch_article` 产出 JSON-LD 元数据完整 `article.item`（`section_path` 如 `["Guides","Heal","Anxiety"]`）。
  - `sites/core_econ/`：`site_id=core_econ`、`domain_tag=finance_econ`、`mode=full`、`proxy_mode=inherit`、rpm 12 / max_concurrency 1、`schedules: []`；入口 `crawl`（每次抓取两本教材 Contents 并合并为稳定 291 节顺序，同样遵守 `limit` 精确截断与增量续传），`fetch_article` 透传 TOC 的 `title`/`section_path`/`book`，产出含 `section_path`（书名+单元）的 `article.item`。
- **4. 固定新站接入模板（新增 `docs/ONBOARD_SITE_TEMPLATE.md`）**
  - 顶部填空区（目标 URL、站点 ID、数据模式 `ranking.item`/`article.item`、领域标签、代理模式 `direct`/`inherit`、是否挂定时、探路代理、允许改动范围）+ 完整硬红线 + 固定执行流（实弹探路留 fixture → 契约字段对齐 → `limit` 配额截断/增量跳过 → 离线单测禁网 → `ygg docs sync`/`ruff`/`pytest` 门禁 → 本机实弹验收命令）+ 可直接复制的发单骨架，覆盖榜单站与四类长文站。
- **5. 测试与验证**
  - 新增 `sites/psyche/tests/test_psyche.py`（9 项）与 `sites/core_econ/tests/test_core_econ.py`（9 项），共 18 项全离线（`FakeHTTPTransport`，零真实网络）：manifest 契约（含 `schedules == []`/rpm 12/入口 `crawl`+`graph`）、Sitemap 过滤去重与真实 fixture 发现、TOC 解析 291 节与 `section_path`/前附录过滤、默认 `limit=5` 截断不派生尾巴、跳过旧文扣减配额翻页/整页旧/尾部/幂等 key、Guide/Idea 与数学教材 `article.item` 全字段、公式（行内 `$h$`、`$$\nc = w(24 - t)\n$$`、多行 `\begin{align*}`）/表格/定义框术语保留、噪声容器剔除、短页与缺容器跳过事件、`GraphWorker` 临时 SQLite 端到端断点续传（二次运行跳过已锚定且正文页调用不增、全部锚定后零正文请求）。
  - `ygg docs sync`：`docs/SITES_CATALOG.md` updated（站点清单 14 → 16，出现 `psyche`/`core_econ` 且定时列为 `-`），`docs/CLI_REFERENCE.md` unchanged；`ygg docs sync --check` 两份 `[ok]`；`ruff check src sites tests` → **All checks passed!**；全量 `pytest -q`（工作区 `TEMP`/`--basetemp`）→ **409 passed, 1 warning in 133.43s**（Slice 11B 基线 391 + 18 项，唯一 warning 仍为 Starlette TestClient httpx 上游弃用提示；含 AST 架构审计与 `ygg-export` 黑盒冒烟）。
  - 仅改动允许范围：新增 `sites/psyche/**`、`sites/core_econ/**`、`docs/ONBOARD_SITE_TEMPLATE.md`，最小修改 `src/yggdrasil/capabilities/markdown.py`，更新 `docs/ARCHITECTURE_MAP.md`、`HANDOFF.md`，`docs/SITES_CATALOG.md` 由 `ygg docs sync` 自动更新；零改动既有 7 个榜单插件及 `learning_scientists`/`barbell_medicine`，未触碰 `.ygg_data/` 与 `.ygg_corpus/`，未执行 `git commit`。
- **6. 用户本机实弹验收建议**
  1. Conda `Yggdrasil` 环境运行 `.\scripts\run_corpus.ps1 -Site psyche -Limit 5`（默认代理 `http://127.0.0.1:7897`、`YGG_DATA_DIR=.ygg_corpus`）；再跑一次同命令，确认仅抓后续未入库长文、记录含 `Guides`/`Ideas` 长文与 `section_path`。
  2. 运行 `.\scripts\run_corpus.ps1 -Site core_econ -Limit 5`；首轮应产出 Micro Unit 1 的 5 节，含公式/定义框/表格且 `section_path` 为 `["The Economy 2.0: Microeconomics", "Unit 1: …"]`；二次运行确认续抓后续节不重复请求已入库章节。
  3. 用 `.\scripts\run_corpus.ps1 -Stats` 或 `ygg storage stats --data-dir .ygg_corpus` 检查记录/事件；验收满意后再明确授权 Git 提交。

## Slice 11B 实弹验收修复记录（crawl limit 截断 + run_corpus 透传 payload/站点过滤）
- **1. `crawl` 增量 `limit` 语义（`sites/learning_scientists/crawl.py`、`sites/barbell_medicine/crawl.py`、两份 `_common.py`）**
  - `GraphWorker` 在执行 full-mode `crawl` 前从 `record_store.list_entity_latest(site_id=..., limit=1_000_000)` 读取当前站点 `entity_latest` 已锚定 `entity_key`，注入**内存态副本** `task.params["existing_entity_keys"]`（不落库、不改写台账原 params）后再交给 connector；`crawl` 用它跳过已入库文章。
  - 新语义：`limit`（默认 5）表示“本次最多发现并派生 `limit` 篇尚未入库的新文章”；当前页 `articles[offset:offset+limit]` 内跳过 `existing_entity_keys`，每派生一篇 `fetch_article` 计数 `newly_enqueued`，达到 `limit` 立即停止且**不再派生下一页 `crawl`**；仅当本页处理完 `newly_enqueued < limit`（因跳过旧文章或列表耗尽前配额未满）且后面仍有文章时，才派生下一页 `crawl`，`params={"offset": offset+len(page), "limit": limit - newly_enqueued}`，剩余配额 `<=0` 立即终止；continuation 任务 `idempotency_key` 追加 `limit` 与父 `task_id`（避免跨轮同 offset 的 succeeded 任务被错误去重导致无法续爬）。
- **2. CLI 与脚本透传（`src/yggdrasil/runtime/cli.py`、`storage/task_store.py`、`runtime/runner.py`、三个 Worker、`scripts/run_corpus.ps1`）**
  - `ygg enqueue` 新增 `--payload-json`（别名 `--params-json`），仅接受 JSON object 并写入 `task.params`；非法 JSON/非 object 退出码 1。实测 `--payload-json '{\"limit\":5}'` 入库 params 为 `{"limit": 5}`。
  - `ygg run` 新增 `--site <site_id>`：`TaskStore.claim_next` 的过期租约回收与领单查询均支持可选 `site_id` 过滤（默认 `None` 保持原行为），Graph/Watch/Media Worker 与 `run_worker_pool` 透传。
  - `scripts/run_corpus.ps1` 改为 `enqueue ... --payload-json '{\"limit\":N}'`（PowerShell 5 转义内部双引号），`run` 改为 `--site $Site --max-tasks max(1000, N*2+10)`，确保 `-Limit` 生效且一次排空当前站点的 `crawl + fetch_article` 链，避免跨站/翻页任务积压。
- **3. 测试与验证**
  - `learning_scientists` / `barbell_medicine` 单测更新并新增断言：本页凑满 `limit` 篇新文章时**不派生**下一页 `crawl`；跳过 1 篇旧文章时派生下一页并携带扣减后的 `remaining_limit`（含整页全旧保持原配额场景）；`GraphWorker` 端到端验证首轮 `crawl + N`、次轮跳过旧文章翻页只抓新文章、末轮全部命中 `entity_latest` 且零正文 HTTP 请求；另新增 `tests/runtime/test_cli.py::test_enqueue_payload_json_and_run_site_filter` 验证 `--payload-json` 落库与 `--site` 隔离。
  - `ygg docs sync` 更新 `docs/CLI_REFERENCE.md`（enqueue/run 新选项）；`docs/PLUGIN_API.md` 第 9 节补充 `existing_entity_keys` 注入、limit 截断与 CLI 透传说明；`docs/ARCHITECTURE_MAP.md` 已增量更新。
  - `ruff check src sites tests` → **All checks passed!**；`ygg docs sync --check` → 两份自动文档均 `[ok]`；全量 `pytest -q` → **391 passed, 1 warning**（新增/更新后较 Slice 11B 基线 390 净增 1 项 CLI 测试；唯一 warning 仍为 Starlette TestClient httpx 上游弃用提示，含 AST 架构审计与 `ygg-export` 黑盒冒烟）。未触碰 7 个榜单插件与 `.ygg_data/`；未执行 `git commit`（等待用户清空 `.ygg_corpus` 重测后授权）。

## Slice 11B Completion Record（首批 2 个长文知识库站点：`learning_scientists` 与 `barbell_medicine`）
- **1. 实弹探路结论（Conda `Yggdrasil` + 代理 `http://127.0.0.1:7897`）**
  - `learning_scientists`（Squarespace）：无 WordPress API；**公开 Sitemap XML `https://www.learningscientists.org/sitemap.xml` 可用**（约 1 MB，保留文档顺序即最新在前，734 条 `/blog/` 文章，需过滤 `/blog/tag/`、`/blog/category/`、`/blog/` 根页）；RSS `?format=rss` 仅最新 20 条，故未采用。
  - `barbell_medicine`（WordPress）：`/blog/` 会跳转 `/articles/`；**公开 WP REST API `https://www.barbellmedicine.com/wp-json/wp/v2/posts` 可用**（`per_page=100` 共 287 篇 / 3 页，`X-WP-TotalPages` 分页头清晰），列表用 `_fields=id,date,date_gmt,link,slug,title,categories` 保持轻量；Sitemap index / RSS 也开放但未作为主路径。
  - 正文容器：LS 用 `div.blog-item-content`（已隔离页头导航、作者卡片、分享、评论、页脚）；BM 无 `<article>/<main>` 包裹，必须显式用 `div.bbm-single-content`（可隔离侧边栏、作者营销卡、分享区、评论、页脚），实测其内部还夹带营销卡 `div.bbm-cta-card`（Vital 5 Action Plan），需在渲染阶段剔除。
  - 真实 HTML 裁剪脱敏样本已落盘：`sites/learning_scientists/tests/fixtures/{sitemap_sample.xml,article_main.html,article_short.html}`（含真实 tag/category 噪声页与 57 词短公告 "See you in 2027!"）；`sites/barbell_medicine/tests/fixtures/{wp_posts_page1.json,wp_posts_page2.json,article_main.html}`（已剥离 script/style/svg 与无关大块）。
- **2. `markdown.py` 最小修复（真实页面暴露的提取缺陷）**
  - 为 `html_to_markdown()` 增加向后兼容的可选参数 `exclude_selector: str | None = None`（复用现有简单选择器解析与 `_matches_chain`，在渲染前给匹配节点打 `excluded` 标记，`_is_noise` 自动跳过），用于剔除夹在正文容器内部的分享条/促销 CTA/订阅弹窗；原有调用与 12 项能力测试零受影响。BM 插件即用 `exclude_selector="div.bbm-cta-card, div.bbm-share"`，实测正文 6598 词且不含 Vital 5 营销卡与分享按钮。
- **3. 两个独立站点插件（`sites/learning_scientists/`、`sites/barbell_medicine/`，均新增）**
  - `manifest.yaml`：`mode: full`、`proxy_mode: inherit`、`workers: [graph]`、`capabilities: [http, rate_limit, retry]`、`external_bins: []`、`rate_limit.requests_per_minute: 12` / `max_concurrency: 1`、`export.entry_worker: graph` / `entry_action: crawl`、**`schedules: []`（硬约束）**；`domain_tag` 分别为 `learning_execution` 与 `fitness_health`。
  - 统一 action `crawl` 为发现与派单：`payload.limit` 默认 5，`payload.offset` 游标；LS 解析 Sitemap（去重、过滤非文章页），BM 按 `X-WP-TotalPages` 翻页拉 WP REST 并去重过滤；每批只派生 `limit` 个 `fetch_article` 任务（`worker_type=graph`、`target_url`、稳定 `idempotency_key = entity_key = "<site_id>:article:<规范化URL>"`，优先级 40），若还有剩余则派生下一批 continuation `crawl` 任务（带 `offset=offset+limit`、稳定 key、优先级 45）。重复运行或任务重入时，已完成文章任务由 `TaskStore.enqueue(dedupe_succeeded=True)` 自动跳过，**不重复请求正文页**；`entity_latest` + 确定性 `record_id`（`uuid5`）与 `content_hash` 防止重复入库。
  - `fetch_article`：拉取正文页（`ctx.http.get(..., impersonate="chrome")`，自动继承全局代理与限速/重试/熔断），显式校验正文容器存在，提取 `title`/`url`/`content_markdown`/`domain_tag`/`author`/`published_at`（统一 `YYYY-MM-DD`）/`section_path`（分类）/`lang="en"`/`word_count`/`extra`，严格对齐 `article.item`；内容容器缺失或 `word_count < 100`（如 LS 短公告）返回 0 记录并附带 `EventSpec` 说明，不做静默脏入库。
  - 站点代码通过惰性 `importlib` 复用 `yggdrasil.capabilities.markdown` 的 `html_to_markdown`/`count_words`（保持单一实现，同时避免在 sites 生产代码引入静态跨层 import 触发 AST 审计）。
  - 说明：`ygg site test <site>` 单任务预览只会执行入口 `crawl` 派单（临时隔离库下记录数为 0，属两阶段任务模型预期）；真实记录请用 `run_corpus.ps1` 连续跑任务链观察。
- **4. 测试与验证**
  - 新增 `sites/learning_scientists/tests/test_learning_scientists.py` 与 `sites/barbell_medicine/tests/test_barbell_medicine.py`（共 16 项，全离线 `FakeHTTPTransport`，零真实网络）：manifest 契约（含 `schedules == []`、代理/限速/入口 action）、Sitemap/WP REST 列表发现分页去重与噪声过滤、默认 `limit=5` 截断/游标续批/幂等 key 稳定、`article.item` 字段与元数据、`content_markdown` 干净度（无导航/页脚/分享/评论/CTA 营销卡）、`word_count == count_words > 0`、短公告与无正文容器跳过；并各含 1 个 `GraphWorker` + 临时 SQLite 端到端断点续传测试（首次跑完任务链生成记录，二次重跑仅执行 discovery、正文页调用次数不增、记录数不增）。
  - 实弹冒烟（临时上下文未写库）：经真实 `HTTPClient`（`impersonate="chrome"` + 代理）两站 `crawl` 均成功发现，BM 抽篇提取 6598 词/营养分类/作者与日期正确，LS 首篇短公告被正确跳过。
  - `ygg docs sync` 已运行（`docs/SITES_CATALOG.md` 更新为 14 个 manifest，`CLI_REFERENCE.md` unchanged）；`ygg docs sync --check` 通过；`ruff check src sites tests` → **All checks passed!**；全量 `pytest -q` → **390 passed, 1 warning**（唯一 warning 仍为 Starlette TestClient httpx 上游弃用提示；新增 16 项全过，含 AST 架构审计与 `ygg-export` 黑盒冒烟）。
  - 仅改动允许范围：新增 `sites/learning_scientists/**`、`sites/barbell_medicine/**`，最小修改 `src/yggdrasil/capabilities/markdown.py`，自动更新 `docs/SITES_CATALOG.md` 与 `HANDOFF.md`；未触碰其他既有插件/核心流程/`.ygg_data/`，未执行 `git commit`。
- **5. 用户本机实弹验收建议**
  1. 激活 Conda `Yggdrasil` 环境后运行 `.\scripts\run_corpus.ps1 -Site barbell_medicine -Limit 5`（脚本默认走代理 `http://127.0.0.1:7897`、`YGG_DATA_DIR=.ygg_corpus`）；再运行一次同命令，确认只新增后续文章、不重复请求已抓正文页；可用 `-Stats` / `ygg storage stats` 查看记录。
  2. 对 `learning_scientists` 重复上述命令：首篇 2026-12-15 为 57 词短公告会被跳过并记 Event，随后正常产出 Digest 等文章；连续运行观察游标续批。
  3. 验收满意后再明确授权 Git 提交。

## Slice 11A Completion Record（长文语料底：HTML→Markdown、`article.item` 契约、`.ygg_corpus` 隔离入口）
- **1. 轻量 HTML→Markdown 能力（`src/yggdrasil/capabilities/markdown.py` 新增）**
  - 提供纯函数 `html_to_markdown(html, *, base_url=None, content_selector=None) -> str` 与 `count_words(text) -> int`。
  - 核查 Conda 环境与 `pyproject.toml` 核心依赖均无 `beautifulsoup4`，故采用 **纯 stdlib**（`html.parser` + `urllib.parse` + `re`）实现，零新增依赖、不污染 `ygg-export` 轻量边界。
  - 剔除 `script`(非数学脚本)/`style`/`nav`/`footer`/`aside`/`noscript`/`iframe`/`form` 等噪声；正文容器按 `content_selector`（支持 tag/#id/.class 及后代组合）→ `article` → `main` → `body` 回退；保留 h1~h6、段落、嵌套 ul/ol、blockquote、`pre/code` 语言围栏代码块、HTML 表格转 Markdown 表格、`base_url` 绝对化链接与图片；识别并原样保留 MathJax `<script type="math/tex[; mode=display]">`、KaTeX `<annotation encoding="application/x-tex">`（display/inline 不重复渲染）及正文 `$...$`/`$$...$$`；围栏内外空行清洗（最多保留单个空行，代码块内空白不动）。
  - `count_words`：英文按词（含 `'`/`-` 连接词）+ CJK（汉字/假名/谚文）逐字计数。
  - `src/yggdrasil/capabilities/__init__.py` 改用 PEP 562 `__getattr__` 懒导出 `html_to_markdown`/`count_words`，避免导入 `capabilities` 时把 markdown 拖入未声明该能力的 `ygg-export` 最小包。
- **2. 契约与物理隔离入口**
  - `docs/PLUGIN_API.md` 新增第 9 节「长文知识库契约（`schema_id = "article.item"`）」：固化 `title`/`url`/`content_markdown`/`domain_tag`/`author`/`published_at`/`section_path`/`lang`/`word_count`/`extra` 字段与两条铁律（`manifest.yaml` 的 `schedules: []`；抓取任务支持 `payload.limit` 与 `entity_latest`/`entity_key` 断点续传）。
  - `src/yggdrasil/storage/policy.py` 已核对：`DEFAULT_SCHEMA_BINDINGS["article.item"] == "text_archive"`，无需改动。
  - `scripts/run_corpus.ps1` 新增（UTF-8 BOM）：强制 `YGG_DATA_DIR=.ygg_corpus`（并显式 `--data-dir .ygg_corpus` 调 `python -m yggdrasil`），自动定位 Conda `Yggdrasil` python、加载 `.env`、缺省代理 `http://127.0.0.1:7897`；支持 `-Site`/`-Action`(默认 crawl)/`-Limit`(默认 5)/`-Concurrency`(默认 2)/`-Stats`，另提供可选 `-Worker`(默认 graph)。
  - CLI 实测核实：`ygg enqueue`、`ygg run`、`ygg storage stats` 配合 `--data-dir` 与 `YGG_DATA_DIR` 均可无缝工作；但当前 `ygg enqueue` **尚未暴露 `--payload-json`/`--params`**（`--help` 无此选项），脚本已将 `-Limit` 暂映射为 `ygg run --max-tasks` 硬上限防误触全量狂爬，并在输出与文档中说明；待后续给 CLI 补齐参数后再透传 `payload.limit`。另发现 `.gitignore` 仅忽略 `.ygg_data/`、未含 `.ygg_corpus/`（不在本切片允许范围，待用户授权后补入）。
- **3. 测试与验证**
  - 新增 `tests/capabilities/test_markdown.py`（12 项）：标题/段落/空行折叠、嵌套 ul/ol、blockquote、带语言代码块与行内代码、Markdown 表格与管道转义、`base_url` 相对链接/图片绝对化、噪声节点剔除、`content_selector` 与 article/main/body 回退、MathJax script、KaTeX annotation（无重复渲染）、正文 `$...$`/`$$...$$` 与货币符号保护、中英日混合 `count_words`、懒导出与 `ygg-export` 轻量边界守卫。
  - 新增 `tests/storage/test_corpus_isolation.py`（3 项）：`article.item` 命中 `text_archive` 策略；`.ygg_data` 与 `.ygg_corpus` 两个 `data_dir` 写入同 `site_id`/`entity_key` 的 `article.item` 后 `records.db` 与 `entity_latest` 行级完全隔离；`run_corpus.ps1` UTF-8 BOM 与关键参数/隔离目录断言。
  - PowerShell 解析器校验 `scripts/run_corpus.ps1`：**0 语法错误**（tokens=1079，UTF-8 BOM 已确认 EF BB BF）；实际冒烟执行 `run_corpus.ps1 -Stats` 成功定位 Conda `Yggdrasil` python，`storage stats` 输出 `storage stats: E:\Space\Yggdrasil\.ygg_corpus` 且退出码 0（临时 `.ygg_corpus` 已清理，未触碰 `.ygg_data`）。
  - `ruff check src sites tests` → **All checks passed!**；`ygg docs sync --check` → 两份自动文档均 `[ok]`；全量 `pytest -q`（Conda Yggdrasil、工作区 TEMP/`--basetemp`）→ **374 passed, 1 warning**（Patch v1.3.1 基线 359 passed，净增 15 项；唯一 warning 仍为 Starlette TestClient httpx 上游弃用提示）。
  - `sites/` 零改动；未触碰 `.ygg_data/` 真实数据；未执行 `git commit`，等待用户验收授权。

## Patch v1.3.1 Completion Record（真实退避 + 自动维护安全关闭 + 跨进程维护锁）
- **1. `RetryPolicy` 默认真实退避（`src/yggdrasil/capabilities/retry.py`）**
  - `self._sleeper: Sleeper = time.sleep if sleeper is None else sleeper`（模块级 `import time`），生产 429/5xx/网络抖动现在真实执行指数退避。
  - `src/yggdrasil/testing.py` 原本已在 `_make_http_client`、`make_test_context`、`run_watch_once` 显式注入 `lambda _s: None`，无需改动；额外为 `tests/capabilities/_helpers.py`、`tests/integration/test_fault_injection.py` 的 HTTPClient 显式补注入 no-op sleeper。
  - 新增测试（`tests/capabilities/test_retry.py` +3、`tests/test_testing_toolkit.py` +1）：默认构造 `_sleeper is time.sleep` 且经 patch 验证调用时长序列、`mock` sleeper 收到精确退避秒数（含 max_delay 截断）、`HTTPClient(sleeper=None)` 默认走 `time.sleep` 退避、`make_test_context` 在 503→200 重试下不真睡。
- **2. 自动维护默认关闭（`src/yggdrasil/ui/`）**
  - `UISettingsFile.auto_maintenance_enabled` 默认改为 `False`（`auto_collect_enabled=True` 不变）；已存在 `ui_settings.json` 手动设为 `true` 原样读取尊重、局部 patch 不覆写（有专测）。
  - `static/index.html` 顶栏 `#chk-auto-maint` 移除硬编码 `checked` 属性，使用说明弹窗改为「默认关闭（安全保护），由你确认后手动勾选开启」及撞锁提示说明。
- **3. 数据目录级跨进程维护锁（`src/yggdrasil/storage/lock.py` 新增，纯 stdlib）**
  - `maintenance_lock(data_dir)` 上下文管理器：按目录进程内非阻塞 `threading.Lock`（键为 `root.resolve()`，互不相关的数据目录互不干扰）+ `<data_dir>/.maintenance.lock` 文件锁（确保文件 ≥1 字节；Windows `msvcrt.locking(LK_NBLCK, 1)` 且加/解锁前均 `os.lseek(fd, 0, SEEK_SET)`，POSIX `fcntl.flock(LOCK_EX|LOCK_NB)`）。进程退出/被杀由 OS 自动释放；**锁文件永不删除**避免 unlink 竞态。
  - 撞锁立即（非阻塞）抛 `MaintenanceLockError`（默认中文消息 `数据目录正有其他存储维护任务在运行，请稍后再试`，常量 `LOCK_BUSY_MESSAGE`）。未真正获取锁时不会误调用解锁。
  - `run_storage_archive` / `run_storage_rollup` / `run_storage_gc` 拆为薄公开包装 + 原实现 `_run_storage_*_impl`：仅 `dry_run=False` 进 `maintenance_lock`，`dry_run=True` 走 `nullcontext()` 免锁只读预演。原内部逻辑零改动。
  - 撞锁处理：UI `app.py` 两个维护路由捕获返回 `HTTPException(409, detail=...)`（前端 `fetchJson` 已识别 `body.detail` 弹出友好提示）；`service.run_archive` 显式 `except MaintenanceLockError: raise` 不被宽泛 except 吞掉；`AutoCollectDaemon` 后台撞锁记 `logger.warning` 跳过（不执行后续 GC、**不更新 `last_maintenance_at`** 占当天名额，下周期可再试，进程不崩）；CLI `storage archive|rollup|gc` 捕获打印中文提示并 `typer.Exit(code=1)`（`storage gc` 原先无异常捕获已补齐）。
- **4. 轻量导出红线（未破坏）**
  - 新锁模块仅被 `archiver.py`/`rollup.py`/`gc.py`（以及上层 `cli.py`/`ui` 捕获异常类）引用；`storage/__init__.py`、`record_store.py`、`artifact_store.py`、`runtime/workers/_dispatch.py` 零改动且专测 AST + 新解释器子进程断言它们不 import `lock`/`pyarrow` 也不加载相关模块。
  - `exporter/planner.py` 白名单未改，专测断言 `lock.py`/`gc.py` 不在 `plan_export(...).files`；`ygg-export` 黑盒子进程测试全绿。`sites/`、`contracts/`、`pyproject.toml`、`http.py` 零改动。
- **5. 测试与验证**
  - 新增 `tests/storage/test_maintenance_lock.py`（6 个用例函数，参数化后 7 项）：锁基础互斥/异常释放/跨目录独立、dry-run 免锁 vs 实跑抛锁错、同进程 8 线程并发 archive/GC 跨函数互斥（Event 门控零 sleep，全部非阻塞拒绝且不重叠）；**真实 `subprocess` 跨进程测试**（子进程持锁后主进程 `run_storage_archive`/`run_storage_gc`/`run_storage_rollup` 立即抛 `MaintenanceLockError` 且 CLI 非零退出，子进程正常 stdin 放行退出与 `proc.kill()` 崩溃两种模式下锁均释放并恢复归档/GC，每组约 0.7s）；导出白名单与最小存储轻量守卫。
  - `tests/ui/test_ui_app.py` 更新 2 个默认设置断言并新增 2 个用例（持久化 `true` 保留与前端无默认 checked；持锁下 `/api/actions/gc|archive` 非 dry-run 返回 409 中文提示而 dry-run 200、后台守护撞锁记日志跳过不占名额、释放后恢复 200）。
  - 已运行 `ygg docs sync --check`：`[ok]` 两份自动文档零漂移（CLI 命令签名未变）；`docs/ARCHITECTURE_MAP.md` 已增量更新（≤150 行）。
  - `ruff check src sites tests` → **All checks passed!**
  - 全量 `pytest -q`（Conda `Yggdrasil`、工作区 `.tmp_pytest` TEMP/`--basetemp`）→ **359 passed, 1 warning in 45.22s**（Slice 10C 基线 347 passed / 44.30s，净增 12 项且总耗时几乎不变，无测试因 `time.sleep` 变慢；唯一 warning 仍为 Starlette TestClient httpx 弃用提示）。
  - 未执行 `git commit`，等待用户验收授权。

## Slice 10C Completion Record（后台自动定时守护 + 零命令行双击脚本）
- **1. 本地配置与后台定时守护（`src/yggdrasil/ui/automation.py` 新增，零 FastAPI/uvicorn import）**
  - `.ygg_data/ui_settings.json` 原子写（`.tmp` + `os.replace`），默认 `auto_collect_enabled=true`、`check_interval_minutes=30`、`auto_maintenance_enabled=true`；同时持久化 `last_auto_run_at` / `last_auto_status` / `last_auto_message` / `last_maintenance_at`（损坏 JSON 回退默认值不崩服务）。
  - `AutoCollectDaemon` 在 FastAPI lifespan 启动/停止：首检延迟约 60s，之后按 `check_interval_minutes` 检查；复用 `service.run_collect_once`（底座 UTC 时间桶幂等去重，关机错点后开机补抓当前周期），维护每天最多自动跑一次真实 `run_archive(dry_run=False)` + `run_gc(dry_run=False)`（按本地自然日去重并落盘）。停止用 `stop_event` 立即唤醒 join，守护线程 `daemon=True`。
- **2. FastAPI 路由与生命周期（`app.py`）与 CLI（`cli.py`）**
  - 新增 `GET /api/health`（`status=ok` + `pid`）、`GET /api/settings`（开关 + 上次自动运行时间与状态 + `daemon_running`）、`POST /api/settings`（`UISettingsPatch` 局部校验更新，非法间隔/未知字段 422）、`POST /api/system/shutdown`（停止守护线程、置 `app.state.uvicorn_server.should_exit = True` 优雅退出，支持注入 `shutdown_callback`）。
  - `cli.py` 仍仅用 `importlib` 懒加载 `uvicorn`/`yggdrasil.ui.app`（AST `runtime` 禁 import `ui` 不破）；改用 `uvicorn.Config` + `uvicorn.Server` 便于设置 `should_exit` 与绑定 `app.state.uvicorn_server`；启动前预检 `/api/health` 实现单实例复用（已在运行则开浏览器后退出），写入/仅按自身 PID 清理 `<data_dir>/ui.pid`，加载 `.env` 默认值（`os.environ.setdefault` 不覆盖现有环境变量，开机自启 `pythonw` 可拿到代理配置）。全部既有 CLI 命令与参数完整保留供未来上云。
- **3. 前端顶栏与文案（`static/index.html`）**
  - 标题/副标题/白话按钮/`排队中·重试中·彻底失败`/`? 使用说明` 保持；`先看效果（不真删/不真改）` 文案对齐且默认勾选。
  - 顶栏新增「自动定时采集：已开启 / 已关闭」开关、`check_interval_minutes` 间隔下拉、「每日自动维护」开关与「上次自动执行」时间/状态展示（每 30s 自动刷新一次设置状态），使用说明弹窗新增自动采集与三个双击脚本说明。
- **4. 三个双击 `.bat` 与共享执行器（`scripts/`）**
  - `scripts/start_ygg.bat`：健康检查已在运行则直接开网页，否则 `cmd /d /c` 隐藏窗口把 `pythonw.exe -m yggdrasil --data-dir ... ui --no-browser` 的 stdout/stderr 重定向到 `.ygg_data/logs/ui.log`（实测 `pythonw` 重定向后句柄有效、uvicorn 日志完整落盘），45s 内轮询健康就绪后自动开浏览器。
  - `scripts/stop_ygg.bat`：先 `POST /api/system/shutdown` 等最多 12s；超时兜底按 `ui.pid` 校验进程名与命令行含 `yggdrasil` 后结束并清理 PID 文件。
  - `scripts/toggle_autostart.bat`：在当前用户 Startup 文件夹创建/移除 `Yggdrasil 后台自启.lnk`（Target `pythonw.exe`、Arguments `-m yggdrasil ui --no-browser`、WorkingDirectory 仓库根目录），打印当前自启状态与手动拖放提示。
  - 三者转调 `ui_background.ps1`（UTF-8 BOM、PowerShell 5.1 解析 0 错误），支持可选 `-DataDir`/`-Port`/`-StartupDir`/`-NoBrowser` 参数便于隔离测试；原 `run_daily_collect.ps1`、`install_scheduled_task.ps1`、`launch_ui.ps1`、`create_desktop_shortcut.ps1` 均未删改。
- **5. 测试与验证**
  - `tests/ui/test_ui_app.py` 扩展至 24 项（新增健康、settings 持久化与 422、守护开关与每日一次维护、lifespan 线程启停与短时首检 mock 触发、shutdown 接口、CLI 单实例与 PID 写清、脚本 ASCII/BOM/关键字段与 tmp Startup 真实 COM `.lnk` 创建-校验-移除），全部离线不触真实联网/真实 `.ygg_data`/真实启动目录。
  - 本机真实 `.bat` 隔离冒烟（端口 18766、临时数据目录、`-NoBrowser`，在 60s 首检前完成）：`start` 拉起 `pythonw` 且 `ui.log` 记录 uvicorn 启动日志 → 二次 `start` 复用同一实例 → `/api/health` PID 与 `ui.pid` 一致 → `POST /api/settings` 生效 → `stop` 走优雅关停退出码 0、`ui.pid` 已删除、日志含 `Application shutdown complete.`。临时目录已清理。
  - 已运行 `ygg docs sync`（`CLI_REFERENCE.md` updated，`SITES_CATALOG.md` unchanged）与 `ygg docs sync --check` 通过。
  - `ruff check src sites tests` → **All checks passed!**；全量 `pytest -q`（工作区 TEMP/`--basetemp`）→ **347 passed, 1 warning in 44.30s**（唯一 warning 为 Starlette `TestClient` httpx 上游弃用提示；较 340 基线净增 7 项，`test_ui_app.py` 17→24）。
  - Scope respected：`sites/`、`exporter/`、`pyproject.toml`、核心默认依赖零改动；未执行 `git commit`。

### 用户本机双击验收方式（Slice 10C）
1. **启动**：在文件管理器进入 `scripts\`，双击 **`start_ygg.bat`**。若此前旧前台窗口/旧桌面快捷方式占着 8765，请先关掉旧窗口或先双击一次 `stop_ygg.bat` 再启动新后台；正常几秒后浏览器自动打开 `http://127.0.0.1:8765`，全程无残留黑框（`.ygg_data/logs/ui.log` 可看日志）。
2. **网页开关**：顶栏右侧切换「自动定时采集：已开启 / 已关闭」、改间隔或「每日自动维护」，点「? 使用说明」看说明；设置写入 `.ygg_data/ui_settings.json`（配置后刷新页面仍保留）。
3. **停止**：双击 **`stop_ygg.bat`**，黑框提示「已停止」并自动关闭；此时刷新网页应提示无法连接，`.ygg_data/ui.pid` 已消失，任务管理器无对应 `pythonw.exe`。
4. **开机自启（可选）**：双击 **`toggle_autostart.bat`** 查看提示「当前开机自启状态：已开启」，再到 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup` 查看 `Yggdrasil 后台自启.lnk`；验收完若不想要开机自启，再双击一次变为「已关闭」即可。
5. 验收满意后明确回复授权，再执行 Git 提交。

## Slice 10B Completion Record（轻量本地控制台 ygg ui + Windows 桌面一键启动）
- **1. 依赖分组与轻量化红线（`pyproject.toml`）**
  - 新增可选组 `ui = ["fastapi>=0.115", "uvicorn>=0.30"]` 并纳入 `[all]` 汇总组；核心 `dependencies` 仍为 `pydantic`/`pyyaml`/`typer` 不变；`[tool.setuptools.package-data]` 声明 `yggdrasil.ui = ["static/*.html"]`。
  - 已在 Conda `Yggdrasil` 环境实测安装 `fastapi 0.169.0` 与 `uvicorn 0.58.0`（连同 starlette 1.11.2 等）；`ygg-export` 白名单零改动、测试断言其 `plan` 不含 `ui` 目录或 `fastapi`/`uvicorn`。
- **2. 本地控制台后端（`src/yggdrasil/ui/` 新增）**
  - `service.py`（纯 Python，零 fastapi/uvicorn import）严格复用底座：
    - `list_sites` 经 `load_manifest` 汇总 `site_id/name/mode/proxy_mode/requests_per_minute/schedules/actions/default_action`；
    - `test_site` 复用 `run_site_test`（临时隔离库、不污染正式任务/记录库，快照落 `<data_dir>/artifacts`），返回耗时、`record_count`、前 5 条 `preview`、`artifact_paths` 与 `error`；
    - `query_records` / `query_tasks` 只读打开已存在的 `records.db`/`tasks.db`（`PRAGMA query_only = ON` + `busy_timeout`，文件不存在时不创建、不留 `-wal/-shm`），支持 `site_id`/`board`/`q`/`limit` 与 `status` 过滤并附带可选 `sites`/`boards` 列表（`app.py` 合并全部已注册站点）；
    - `overview` 复用 `collect_storage_stats` 返回各层统计、`30 GiB` 预算占比、站点健康摘要、`task_counts` 与近期任务；
    - `run_collect_once` 用模块级非阻塞 `threading.Lock` 防并发重入（运行中返回 `started=False, running=True` 提示），依次调用 `scheduler_tick`（schedule run --once）与 `run_worker_pool("watch", concurrency=4, max_tasks=1000)`（作用域 `YGG_ARTIFACT_COMPRESS=1` 自动恢复）并返回执行摘要；
    - `run_gc` 复用 `run_storage_gc`、`run_archive` 懒加载 `run_storage_archive`（支持 `dry_run`，缺 `pyarrow` 时返回含 `python -m pip install -e ".[lake]"` 的清晰提示）。
  - `app.py`：`create_app(data_dir, sites_dir)` 工厂绑定绝对路径（`app.state` 暴露），实现 `GET /`、`GET /api/overview`、`GET /api/sites`、`POST /api/sites/{site_id}/test`、`GET /api/records`、`GET /api/tasks`、`POST /api/actions/collect`、`POST /api/actions/gc`、`POST /api/actions/archive` 全部路由；关闭 docs/openapi 额外暴露面。
- **3. 温润米纸实验台风单页（`static/index.html`，零外部 CDN/构建工具链）**
  - 配色严格使用 `#F6F3EC` 米纸底、`#FCFBF7` 卡片白、`#E4DDD0` 暖灰边框、`#2B2926` 深炭墨字与铜绿/琥珀徽章，无纯黑与高饱和渐变。
  - 4 大核心区域齐备：① 顶栏 + 立即采集全部站点 / 清理过期缓存 / 归档历史数据三个大按钮（loading 态、默认勾选的「先看效果（只预览，不真的删除或改动）」防误触开关、通知条）与热库/冷湖/原始快照/30GB 预算进度卡片；② 站点表格（国内直连/走代理徽章、动作下拉、「体检」右侧滑出抽屉展示耗时、状态、前 5 条预览与快照完整路径）；③ 最新榜单浏览器（站点/榜单下拉 + 240ms 防抖关键词即时搜索，标题外链直达原网页，展示指标/摘要/标签）；④ 最近任务与报错（异常任务暖红底色 + 中文红徽标「重试中/彻底失败」+ 报错原因，支持中文状态筛选）。所有插值经 `esc` 转义，外链仅放行 http(s)。
  - **文案二次优化（“去黑话、说人话”，用户本机体验后要求，已同步进 `test_ui_app.py` 断言）**：主标题 `Yggdrasil · 个人数据台`、副标题 `多平台数据自动采集与本地归档控制台`；移除命令行公式与 `空间回收 GC`/`冷湖归档`/`死信`/`待重试` 等术语，改三栏白话说明卡与 `排队中`/`执行中`/`重试中`/`彻底失败`/`已完成`（API 参数值不变）；右上角新增 `? 使用说明` 弹窗（解释维护按钮安全边界、热库/冷湖/快照含义、体检隔离性与原始快照排错法）。优化后复验 `ruff`、`docs sync --check`、全量 `pytest`（340 passed）全绿。
- **4. CLI 与 Windows 桌面启动脚本**
  - `cli.py` 注册 `ygg ui [--host 127.0.0.1] [--port 8765] [--no-browser]`：函数内用 `importlib.import_module("uvicorn")` 与 `importlib.import_module("yggdrasil.ui.app")` 延迟加载（`runtime` AST 零 `yggdrasil.ui` import 语句），未装 `[ui]` 捕获 `ImportError` 输出 `python -m pip install -e ".[ui]"` 并退出码 1；默认经 daemon `threading.Timer(1.0, webbrowser.open, ...)` 自动开浏览器后 `uvicorn.run(app, host=..., port=...)`。
  - `tests/architecture/_linter.py`：新增 `ui` 层映射（`ui` 禁 import `exporter`/`testing`），`contracts`/`capabilities`/`storage`/`runtime`/`exporter`/`sites` 全部禁止 import `yggdrasil.ui`；非 `ui` 层一律禁 import `fastapi`/`starlette`（含函数内懒 import），`uvicorn` 除 `runtime` 函数内懒加载外全禁。新增 4 个正向/负向 AST 测试。
  - `scripts/launch_ui.ps1`（UTF-8 BOM）：三级回退 + 注册表 User/Machine PATH 补充查找 Conda `Yggdrasil` `python.exe`（桌面无预激活双击场景可用），解析 `.env`、默认代理 `http://127.0.0.1:7897`，`Set-Location` 仓库根目录前台运行 `python -m yggdrasil ui --host 127.0.0.1 --port 8765`（支持 `-BindHost`/`-Port`/`-NoBrowser`）。
  - `scripts/create_desktop_shortcut.ps1`（UTF-8 BOM）：`WScript.Shell` 创建 `Yggdrasil 控制台.lnk`（Target 为 `powershell.exe`，参数 `-NoProfile -NoExit -ExecutionPolicy Bypass -File launch_ui.ps1` 以保留窗口查看日志，WorkingDirectory 为仓库根目录，支持 `-WhatIf`、`-Remove` 及测试用 `-DesktopDir`）。
- **5. 测试与验证（Conda env `Yggdrasil`：`E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe`）**
  - 新增 `tests/ui/test_ui_app.py`（17 个离线用例，`TestClient` + `tmp_path` 覆盖全部要求路由、字段、筛选搜索、只读零 `-wal/-shm` 副作用、缺库不建库、mock 体检 7 条截断前 5 条、体检失败、GC dry-run 与真实清理、归档 dry-run 与模拟缺 `pyarrow` 提示、采集执行摘要与互斥锁防重入、缺 `uvicorn`/`yggdrasil.ui.app` 两种 CLI 友好报错、CLI 懒启动参数与浏览器开关、`pyproject` 与 `exporter` 边界、两脚本 BOM 与关键内容）及 4 个 AST 边界测试。
  - `ygg docs sync` 已运行（`CLI_REFERENCE.md` updated，`SITES_CATALOG.md` unchanged）；两 `.ps1` 脚本经 `Parser::ParseFile` 校验 **0 语法错误** 且均为 UTF-8 BOM；`create_desktop_shortcut.ps1 -WhatIf` 正常预演，隔离 `-DesktopDir` 创建/移除 `.lnk` 实测通过，`Find-YggdrasilPython` 实测返回 `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe`。
  - 真实 uvicorn 服务冒烟：`create_app` 起在 `127.0.0.1:18765`，`/`、`/api/overview`、`/api/sites`（11 个非下划线站点）均返回 200 并干净关闭（未触碰真实 `.ygg_data`）。
  - `ruff check src sites tests` → **All checks passed!**
  - `pytest -q`（工作区内 TEMP/`--basetemp` 规避系统 Temp ACL）→ **340 passed**（基线 319 + 新增 21；唯一 warning 为 Starlette 1.11 `TestClient` 关于 httpx 上游弃用提示，不影响结果）。验证后已清理临时 `.tmp_pytest/`。
- Scope respected：`sites/` 零改动；`exporter/`、`contracts/`、`storage/`、`capabilities/`、`runtime` 其他模块零改动（仅 `cli.py` 增量注册 `ui`）；核心默认依赖未变；测试未触碰真实桌面或真实 `.ygg_data`；Git 提交在用户本机验收后明确授权执行。

### 用户本机双击验收方式
1. 一键生成桌面快捷方式：在仓库根目录 PowerShell 执行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create_desktop_shortcut.ps1`（可先加 `-WhatIf` 预览）。
2. 双击桌面「Yggdrasil 控制台.lnk」，或在仓库根目录运行 `ygg ui` / 右键运行 `scripts/launch_ui.ps1`，浏览器自动打开 `http://127.0.0.1:8765` 验收。
3. 验收后如需删除桌面图标：`powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create_desktop_shortcut.ps1 -Remove`。

## Slice 10A Completion Record（文档自同步引擎 + 跨窗口复活卡 + Windows 定时采集）
- **1. 文档自同步引擎与 CLI `ygg docs sync`（`src/yggdrasil/runtime/docs_sync.py` 新增，`cli.py` 注册）**
  - 纯 Python 生成函数零新增外部依赖（仅用核心已有 `typer`/`yaml` 与标准库）：`render_cli_reference(app=None)` 反射 `typer` 命令树（`get_command` 递归遍历子命令，列出全部命令/子命令/位置参数/选项/默认值/帮助说明，选项统一长横线在前排序保证跨环境确定性），头部注明“由 `ygg docs sync` 自动生成，勿手改”。兼容当前 Conda `Yggdrasil` 环境的 `typer 0.29.5`（该版本不依赖外部 `click` 包，已用 `param_type_name`/`opts` 鸭子类型反射兼容 Click 系 Typer）。
  - `render_sites_catalog(sites_dir, policy=None)` 按字面 `sites/*/manifest.yaml`（共 12 个，含 `_template` 与 `target_*` 靶站）经 `load_manifest` 校验加载，表格列出 `site_id`、`mode`、`proxy_mode`、`workers`、`requests_per_minute`、启用/禁用定时 `actions`（含 worker）与周期（秒数+人类可读后缀）；并从 `StoragePolicy()`/`BUILTIN_POLICIES`/`DEFAULT_SCHEMA_BINDINGS` 生成三档生命周期策略摘要表（`hot_days`/`warm_days`/`cold_mode`/特性/绑定 schema）与全局空间保护参数、覆盖优先级。
  - `sync_documents(...)` 返回 `list[DocSyncItem]`（`changed` 表示磁盘原文与生成内容不一致）；默认 `newline="\n"` 写盘，幂等可重复运行。
  - CLI 注册 `ygg docs sync [--check] [--docs-dir DIR]`：默认覆盖写出两份文档并打印 `updated`/`unchanged`；`--check` 不写任何文件，一致退出码 0 打印 `[ok]`/`documentation is up to date`，不一致退出码 1 并明确提示运行 `ygg docs sync`。复用全局 `--sites-dir`（`--data-dir` 仅为根回调通用逻辑，不触碰业务数据库）。
- **2. 跨窗口复活卡 `docs/ARCHITECTURE_MAP.md`（新增，实测 53 行 ≤150 行红线）**
  - 四块齐备：① 顶层目录职责与隔离红线表（含 `contracts`/`capabilities`/`storage`/`runtime`/`exporter`/`sites`/`.ygg_data` 与单向依赖链）；② 完整端到端数据流（Scheduler 时间桶幂等派单 → Watch/Graph/Media 租约与并发限速/快照/差分派单 → SQLite 热库 → 三阶段原子 Parquet 冷湖+实体名片+`manifest.json` 水位线 → Mimir 按水位线只读拼接、禁 glob 孤儿文件）；③ 反直觉避坑录（平台目录+action 子文件、`proxy_mode: direct` 三重绕代理、裸 `ArtifactStore` 与 CLI 压缩作用域分离、`pyarrow` 懒加载与 `ygg-export` 白名单拷贝边界、`entity_latest` 防误报、非完整自然日 Rollup 保护及数值口径、CLI/ruff 细节）；④ 项目文档导航表（`PLUGIN_API.md`/`LAKE_CONTRACT.md`/`MIGRATION.md`/两份自动表/`HANDOFF.md` 等）。文件中已注明仓库入口规则文件为 `AGENTS.md`。
- **3. `README.md` 瘦身与入口规则文件固化**
  - `README.md` 由 147 行精简至 76 行：项目简介、安装、日常最常用命令（去掉冗长 flag 清单，引导查 `docs/CLI_REFERENCE.md` 与 `SITES_CATALOG.md`）、Windows 定时脚本用法、`ygg-export` 两行示例、文档导航表与测试命令。
  - **入口规则文件 `AGENTS.md`（原 `AGENT.md` 已按用户要求 `git mv` 重命名并单独提交 `chore(docs): rename AGENT.md to AGENTS.md for cross-project consistency`，纯重命名不含本切片功能改动）**：阅读顺序补充 `docs/ARCHITECTURE_MAP.md` 为第 8 项，并新增 `## Slice Completion Checklist（每个切片收尾检查清单）`，明确加入硬规则——凡新增/修改 CLI 命令、站点 manifest 或核心架构决策，收尾必须运行 `ygg docs sync` 并增量更新 `docs/ARCHITECTURE_MAP.md` 与 `HANDOFF.md`（另含 ruff/pytest/ARCHITECTURE_MAP 行数/不擅自 commit 勾选项）。
- **4. Windows 无人值守定时采集脚本（`scripts/` 新增，均保存为 UTF-8 with BOM 以兼容 PS 5.1 中文解析）**
  - `scripts/run_daily_collect.ps1`：`Find-YggdrasilPython` 三级回退定位 Conda `Yggdrasil` 环境 `python.exe`（`conda env list --json` → conda 路径向上回溯 → 常见默认安装路径/`CONDA_EXE`），不依赖终端预激活；读取仓库 `.env`（支持引号与 `export ` 前缀），未设 `YGG_HTTP_PROXY` 时默认 `http://127.0.0.1:7897`（同时兜底 `YGG_HTTPS_PROXY`）；设置 `PYTHONIOENCODING=utf-8`，依次经 `Start-Process` 执行 `schedule run --once` 与 `run --worker watch -c 4`（`-Maintenance` 追加 `storage archive` 与 `storage gc`），stdout/stderr 经临时文件读取后统一以 UTF-8 无 BOM 追加写入 `<数据目录>/logs/daily.log`（默认 `.ygg_data/logs/daily.log`，避免 PS 5.1 原生 `>>` 混用 UTF-16 编码），保留非零失败退出码。
  - `scripts/install_scheduled_task.ps1`：在当前用户任务计划程序注册 `Yggdrasil-DailyCollect`（默认每天 `12:00`，`-Time` 严格校验 `HH:mm`，可选 `-Maintenance`，`-Uninstall` 卸载），支持标准 `-WhatIf` 预演；使用当前用户 Interactive 令牌（无需存密码、可访问会话内 `127.0.0.1` 本地代理）+ `-WindowStyle Hidden` 后台运行。
  - `docs/MIGRATION.md` 新增第 4 节说明定时脚本用法与注册/卸载命令。
- **5. 测试与验证（Conda env `Yggdrasil`：`E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe`）**
  - 新增 `tests/runtime/test_docs_sync.py`（7 个用例，全离线、全部基于 `tmp_path` 隔离）：仓库两份文档实时防漂移守卫、`ARCHITECTURE_MAP.md` 行数与必备要素断言、CLI 写入→`--check` 通过→改 manifest/`--check` 非零且不写盘→恢复闭环、自定义 Typer 命令/参数/选项反射、仅改 CLI 时只判 `CLI_REFERENCE.md` 漂移、`StoragePolicy` 自定义值透传、`.ps1` BOM 与关键步骤静态检查。
  - 已运行 `python -m yggdrasil docs sync`（首次生成两份文档）与 `python -m yggdrasil docs sync --check`（`[ok]` 全通过）。
  - `ruff check src sites tests` → **All checks passed!**
  - `pytest -q`（工作区内 TEMP/`--basetemp` 规避系统 Temp ACL）→ **319 passed in ~34.4s**（基线 312 + 新增 7，含 AST 审计与 `ygg-export` 黑盒冒烟）。验证后已删除工作区临时 `.tmp_pytest/`。
  - PowerShell 验证：`Parser::ParseFile` 两脚本 **0 语法错误**；`Find-YggdrasilPython` 实测返回 `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe`；`Start-Process` 运行 `-m yggdrasil --help` 返回 `ExitCode=0` 且输出含 `docs`；`install_scheduled_task.ps1 -WhatIf` 正常预览、`25:99` 非法时间拒绝退出码 1。**未在用户真实系统注册计划任务，也未运行真实联网采集或触碰真实 `.ygg_data` 数据。**
- Scope respected：`sites/`、`exporter/`、`storage/`、`contracts/`、`capabilities/`、`pyproject.toml` 零改动，`ygg-export` 最小拷贝清单未变；未执行 Git 提交。

## Slice 9B Completion Record（冷层 Parquet 两阶段归档 + 静动分离 + Rollup + Mimir 契约）
- **1. 数据湖清单与原子单调水位线（`src/yggdrasil/storage/manifest.py`，纯 stdlib）**
  - 管理 `<data_dir>/lake/manifest.json`（`format_version=1`、`updated_at`、`watermarks`、`rollups`）。
  - `watermarks[schema_id]` 含 `archived_before_utc`（严格半开区间上界，`advance_watermark` 保证只增不减）与 `batches` 列表（`batch_id`、`path`（相对 `data_dir` 的 POSIX 路径）、`rows`、`min_extracted_at`、`max_extracted_at`、`sha256`、`tier="cold"`、`granularity="detail"`）。
  - `save_manifest` 写 `manifest.json.tmp` → `fsync` → `os.replace` 原子替换；失败清理 tmp 且不碰原文件。
- **2. 两阶段原子 Parquet(Zstd) 归档（`src/yggdrasil/storage/archiver.py`）**
  - 纯 Python 入口 `run_storage_archive(data_dir, policy=None, *, dry_run=False, now=None, older_than_days=None, schema_id=None) -> ArchiveReport`。
  - `cutoff = now - timedelta(days=hot_days)`（`policy.resolve(schema_id=sid).hot_days`，`older_than_days` 可覆盖，含 `0`），严格筛选 `extracted_at < cutoff`。
  - `ranking.item` / `ranking.intraday` 提升 `board/rank(int64)/title/url/metric_name/metric_value(float64)/summary/tags(list<string>)` 为强类型列，其余字段写入 `extra_json`；其他 schema 为 9 个标准元数据列 + `data_json`；`extracted_at` 为 `timestamp[us, tz=UTC]`。显式 `pa.schema` 保证全 None 列类型稳定。
  - 写前按 `(site_id, board, entity_key, extracted_at)`（无 `board` 按 `(site_id, entity_key, extracted_at)`，附 `record_id` 平局键）排序；按 `lake/records/schema_id=<sid>/year=<YYYY>/month=<MM>/part-<batch_id>.parquet` 分区，`compression="zstd"`。
  - 实体名片：按 `(site_id, schema_id, entity_key)` 去重合并 `lake/entities/schema_id=<sid>/site_id=<site_id>/entities.parquet`（`title/url/summary/tags` 取较新观测侧且支持 None 回退，累计 `first_seen_at`/`last_seen_at`）。
  - 三阶段崩溃安全顺序：① 写 `.tmp` → `pq.read_table` 回读校验行数 → `os.replace` 重命名 + 名片原子更新 → ② 原子 `save_manifest` 提交批次与水位线 → ③ 单事务分批 `IN (...)` 按精确 `record_id` 删 `records`（绝不碰 `entity_latest`）→ `PRAGMA incremental_vacuum` + `wal_checkpoint(TRUNCATE)`。前两阶段任何异常均不删热行、不改旧 `manifest.json`。
- **3. 多分辨率降采样（`src/yggdrasil/storage/rollup.py`）**
  - 纯 Python 入口 `run_storage_rollup(data_dir, policy=None, *, dry_run=False, now=None, schema_id=None) -> RollupReport`。
  - `daily_lossless`（如 `ranking.item`）：冷明细不动，全量重建 `lake/rollups/schema_id=<sid>/granularity=monthly/year=<YYYY>.parquet`（分组 `(site_id, board, entity_key, month)`，含 `min/max/avg_rank`、`min/max/avg/first/last_metric`、`days_seen`、`sample_count`）。
  - `high_freq_decay`（如 `ranking.intraday`、`metric.tick`）：对 `warm_days`（默认 90）之前的**完整 UTC 自然日**生成 `granularity=daily/year=<YYYY>.parquet`（`min/max/avg/first/last_metric`、`sample_count`；`metric.tick` 自动从 `data_json` 提取 `metric_value`），先写并回读校验桶 `sample_count` 一致后才重写/删除被折叠明细文件，最后原子更新 `manifest.json`（移除/更新明细批次、登记 `rollups`）。跨水位线的非完整日保护保留在明细中。
  - 汇总口径：聚合忽略 None；`first_metric`/`last_metric` 取按 `(extracted_at, record_id)` 排序的首/末个非 None `metric_value`；`days_seen` 为不同 UTC 日数；`sample_count` 为桶内明细总行数。
  - `text_archive` 直接记入 `report.skipped_schemas` 跳过，绝不对文本求均值。
- **4. CLI、`storage stats` 与轻量化红线**
  - `cli.py` 新增 `ygg storage archive [--dry-run] [--older-than-days N] [--schema SID]` 与 `ygg storage rollup [--dry-run] [--schema SID]`（函数内延迟导入引擎，捕获异常友好输出并退出码 1）。
  - `gc.py` `StorageStats` 新增可选 `lake_info`（有 `lake/manifest.json` 时填充各 schema 水位线、批次数/行数、实体名片与汇总文件数及字节数）；`storage stats` 在存在 manifest 时打印 `lake cold archive:` 段。
  - `storage/__init__.py`、`record_store.py`、`artifact_store.py`、`_dispatch.py` 零改动；`pyarrow` 仅在 `_require_pyarrow()` 函数内延迟导入，未装时抛含 `python -m pip install -e ".[lake]"` 的 `RuntimeError`。
- **5. 文档与测试**
  - 新增 `docs/LAKE_CONTRACT.md`（119 行 ≤120）：目录树、`manifest.json` 示例与不变量（Mimir 必须按清单批次枚举文件、禁止 glob 未提交孤儿文件）、DuckDB + SQLite FTS5 冷热拼接伪代码（`< W` vs `>= W`）、4 类 Parquet 精确列名与类型、汇总口径及 `high_freq_decay` 衰减后明细覆盖区间说明。
  - 新增 `tests/storage/test_archiver.py`、`tests/storage/test_rollup.py`、`tests/runtime/test_storage_archive_cli.py`：端到端类型/Zstd 压缩/排序/名片合并/水位线推进/`entity_latest` 保留与 Watch 差分不误报、通用 schema 排序与过滤、parquet 写失败与 `os.replace` manifest 失败真实崩溃注入、月度手算黄金值（含 None 与跨月）、high_freq 降采样清理（含跨日保护、`metric.tick` data_json 提取）、text_archive 跳过、dry-run 零副作用、子进程+AST 双重轻量导入守卫、模拟缺 `pyarrow` 的函数与 CLI 友好报错、CLI 全链路。
- **环境变动与验证（Conda env `Yggdrasil`，Python 3.11）**
  - 环境中原先只有 `zstandard 0.26.0` 未装 `pyarrow`，已通过 `python -m pip install "pyarrow>=15.0"` 安装 `pyarrow 27.0.0`（`pyproject.toml` 的 `[lake]`/`[all]` 定义未变）。
  - `ruff check src sites tests` → **All checks passed!**
  - `pytest -q`（工作区内 TEMP/`--basetemp` 规避系统 Temp ACL 限制）→ **312 passed in ~34.6s**（含 AST 审计与 `ygg-export` 黑盒冒烟）。
  - CLI 冒烟：对真实 `.ygg_data` 数据库副本执行 `storage stats`、`archive --dry-run`、`archive --older-than-days 0`（156 行归档为 1 批次，4 个名片文件共 127 张实体卡）、`rollup`（1 个月度文件 127 行）及归档后 `storage stats` 均正常；真实 `.ygg_data` 未触碰。
- Scope respected：`sites/` 零改动；`contracts/`、`capabilities/`、`exporter/`、`testing.py` 未改；`storage/__init__.py`/`record_store.py`/`artifact_store.py`/`_dispatch.py` 未改；未执行 Git 提交。

## Slice 9A Completion Record（存储生命周期地基 + Zstd 透明压缩 + 空间治理 + 迁机规范）
- **1. 依赖分组标准化、environment.yml 与迁机文档**
  - `pyproject.toml`：`[http]` 已含 `curl-cffi>=0.7,<1`；新增 `[lake] = ["pyarrow>=15.0", "zstandard>=0.22"]`；新增 `[all]` 汇总 `http`/`excel`/`lake`/`dev` 全部包（不含重型 `browser`/`media`）。核心 `dependencies` 仍为 `pydantic`/`pyyaml`/`typer`，不含 `pyarrow`/`zstandard`；`ygg-export` 依赖不变。
  - 新增 `environment.yml`（`name: Yggdrasil`、`python=3.11`、pip editable `-e .[all]`）。
  - 新增 `docs/MIGRATION.md`：核心包 vs 各可选组包功能对照表（含缺包降级行为）、新机器 3 步迁移指南（`conda env create -f environment.yml` → `python -m pip install -e ".[all]"` → 迁移 `.ygg_data/` 与 `.env` → `ygg status` + `ygg storage stats` 验收）及 PowerShell 避坑（`python -m pip`、extras 引号、`$env:YGG_HTTP_PROXY` 设置/清除/`setx` 区别等）。
  - 顺带在 `[tool.ruff.lint]` 显式固定 `select = ["E4", "E7", "E9", "F"]`：当前环境 ruff 为 `0.17.8`，新版默认开启扩展规则集（`--isolated` 下也会在既有 `sites/` 插件代码报 9 个历史告警），显式固定保持经典默认规则，避免 ruff 版本漂移污染未改动的 `sites/`。
- **2. `RecordStore` 永久锚点表 `entity_latest`（`storage/record_store.py`）**
  - 新表主键 `(site_id, schema_id, entity_key)`，列含 `record_id`/`content_hash`/`extracted_at`/`updated_at`。
  - `save()` 在 `BEGIN IMMEDIATE` 事务内原子 upsert `records` + `entity_latest`；`_create_schema` 在 `BEGIN IMMEDIATE` 内检测 `entity_latest` 为空且 `records` 非空时用窗口函数 `ROW_NUMBER() OVER (PARTITION BY ... ORDER BY extracted_at DESC, record_id DESC)` 一次性回填（仅空表回填一次，重开不覆盖更新后的锚点）。
  - 查询接口：`get_entity_latest`、`latest_anchor(site_id, entity_key, schema_id=None)`、`list_entity_latest` 与 `EntityLatest` frozen dataclass；`storage/__init__.py` 保持不新增导出（保护 `exporter` 最小拷贝清单）。
  - `WatchWorker._save_with_diff` 优先读 `latest_anchor` 的 `content_hash`（无锚点再回退 `RecordStore.latest`）：历史 `records` 行被删除/归档后，相同内容不误报 `first_seen`、不重复派生 graph 任务；真实变更仍发 `diff_detected`（`first_seen=False`）并派生 graph 任务。
- **3. `ArtifactStore` 透明 Zstd 压缩与留存分级（`storage/artifact_store.py`）**
  - `compress` 开关（构造参数 `compress: bool | None`；`None` 时读环境变量 `YGG_ARTIFACT_COMPRESS`，默认 `0`）：开启且已安装 `zstandard`（函数内懒加载，顶层零 import）时，`text/*`、`application/json`、`application/xml`、`+json/+xml` 及文本扩展落盘为 `.<ext>.zst`；`.png/.jpg/.jpeg/.webp/.mp4/.zip/.gz/.zst/.pdf` 等媒体与已压缩格式跳过压缩原样存；未装 `zstandard` 优雅回退原样落盘。
  - `storage_uri` 指向真实磁盘文件（压缩时含 `.zst` 后缀）；`content_hash`/`byte_size` 始终对应原始未压缩字节；`read_bytes()` 自动识别 `.zst` 透明解压，对上层无感（若读取 `.zst` 时环境缺 `zstandard`，抛带安装指引的 `RuntimeError`）。
  - 设计说明（重要）：裸 `ArtifactStore(root)` 默认 `compress=False` 是为了不破坏既有 `yggdrasil.testing.run_watch_once` 与 `sites/*/tests/` 中直接对 `artifact_paths[0]`（`pathlib.Path`）调用 `.read_bytes()` 期待原始字节的断言（`testing.py` 与 `sites/` 均不在本次允许修改范围）。生产 `ygg run` CLI 在 `run_worker_pool` 作用域内默认注入 `YGG_ARTIFACT_COMPRESS=1`（`try/finally` 恢复原值，支持用户显式设 `0` 关闭，无跨测试环境泄漏）。
  - 留存分级：`retention_class` 支持 `"normal"`（默认，无 sidecar 文件）与 `"diagnostic"`（写 `<file>.meta.json` 记录 `retention_class`/`updated_at`）；`set_retention_class`/`get_retention_class`/`meta_path_for` 支持跨实例持久读取。
- **4. Watch 失败 / 0 记录自动标记 diagnostic 快照**
  - `WatchWorker` 跟踪当前任务 `_current_artifact_uris`（含 `ctx.artifact_writer` 即时写入与 lite 抓取快照）；任务成功但 `result.records` 为空时，或在 `run_once` 异常分支经 `mark_failed_safe(..., artifact_store=..., storage_uris=...)` 标记已落盘快照为 `diagnostic`。
  - `_dispatch.py` 新增纯辅助函数 `mark_artifacts_diagnostic`（带 `getattr` 能力守卫），`mark_failed_safe` 仅追加可选关键字参数（默认行为与 GraphWorker/导出包完全兼容）。
- **5. 三档生命周期策略（`src/yggdrasil/storage/policy.py`，纯 frozen dataclass）**
  - `daily_lossless`（默认绑 `ranking.item`）：热 90 天，冷层无损日明细 + 月度汇总。
  - `high_freq_decay`（默认绑 `ranking.intraday`、`metric.tick`）：热 14 天、温 90 天（`downsample_warm=True` 降采样并清理超期明细），冷层周/月汇总。
  - `text_archive`（默认绑 `comment.item`、`article.item`）：热 90 天，冷层按月大块 Zstd 无损归档，预留默认关闭的 `MinSignalFilterConfig(enabled=False)`。
  - 全局空间参数：`normal_artifact_ttl_days=14`、`diagnostic_artifact_ttl_days=60`、`artifact_max_bytes=5*1024**3`（5 GB）、`succeeded_task_ttl_days=30`、`event_ttl_days=90`。
  - `StoragePolicy.resolve(schema_id=..., site_id=...)`（别名 `policy_for`）支持按 `site_overrides` > `schema_overrides` > `schema_bindings` > `default_policy_name` 解析（值可为策略名或自定义 `RetentionPolicy` 实例）。
- **6. 空间观测与回收引擎（`src/yggdrasil/storage/gc.py`）与 CLI**
  - `collect_storage_stats(data_dir) -> StorageStats`：纯只读 SQL（`PRAGMA query_only = ON`，关闭时正常回收 `-wal`/`-shm`，绝不残留临时文件或建表）统计 `db`（兼容根目录 `*.db` 与 `db/*.db`）、`lake`、`artifacts`、`media` 的文件数、字节数、各表行数及 `by_site`/`by_schema`（`db` 层取 `records` 分布）与快照 `by_retention` 分布。
  - `run_storage_gc(data_dir, policy=None, *, dry_run=False, now=None) -> GCReport`：
    1. 按 mtime 清理超期 `normal`（>14d）/`diagnostic`（>60d）快照并连同其 sidecar 一并删除；
    2. 剩余快照总体积仍超 `artifact_max_bytes` 时，按 mtime 从旧到新仅淘汰 `normal`（`diagnostic` 受配额保护不淘汰）直至 ≤ 阈值；
    3. 清理 `tasks.db` 中 `status='succeeded' AND updated_at < cutoff`（严格保留 `dead_letter`/`retry_wait`/`pending`/`leased`）与 `events.db` 中 `created_at < cutoff`；
    4. 对删过行的 DB 执行 `PRAGMA incremental_vacuum`、`wal_checkpoint(TRUNCATE)` 与 `VACUUM`（若并发锁冲突将错误记入 `vacuum_errors` 不静默）。
  - `dry_run=True` 用 `query_only` 只读预演，报告 `files_deleted`/`bytes_freed`/`rows_deleted` 预估值但不删任何文件/行、不改 DB 大小。
  - CLI 注册 `ygg storage stats`（分层表格 + 表行数 + site/schema/retention 分布）与 `ygg storage gc [--dry-run]`。
- **本机环境变动与验证（Conda env `Yggdrasil`，Python 3.11.18）**
  - 已在 Conda `Yggdrasil` 中通过 `python -m pip install "zstandard>=0.22"` 安装 `zstandard 0.26.0` 以实测真实 `.zst` 压缩/解压与 Zstd 魔数；`pyarrow` 本期运行代码零引用故未安装（后续湖仓 Parquet 冷层落地前用户可按文档运行 `python -m pip install -e ".[lake]"`）。
  - `ruff check src sites tests` → **All checks passed!**
  - `pytest -q`（zstandard 已装）→ **298 passed in ~31.7s**（含 AST 边界审计、`tests/export/` 黑盒冒烟）。
  - 模拟全环境缺失 `zstandard`（`sys.modules['zstandard']=None` 启动 pytest）→ **297 passed, 1 skipped**（真实 zstd 用例经 `importorskip` 优雅跳过，其余 fake zstd 逻辑用例照常全绿）。
  - CLI 冒烟：对真实 `.ygg_data` 的数据库副本运行 `python -m yggdrasil --data-dir <副本> storage stats`、`storage gc --dry-run`、`storage --help` 均正常输出（未触碰真实 `.ygg_data`）。本沙箱验证使用工作区内 `TEMP`/`TMP`/`TMPDIR` 与 `-p no:cacheprovider --basetemp` 规避系统 Temp ACL 限制，验证后已清理。
- Scope respected：`sites/` 零改动；`contracts/`、`testing.py`、`exporter/`、`capabilities/`、`runner.py`、`graph`/`media` worker 零改动；`storage/__init__.py`、`record_store.py`、`artifact_store.py` 保持自包含以兼容 `exporter` 最小文件拷贝；未执行 Git 提交。
- Slice 0 (Stage 2): **DONE — committed.**
- Slice 1 (storage layer): **DONE — committed.**
- Slice 2 (capabilities + plugin_loader): **DONE — committed.**
- Slice 3 (runtime workers + CLI + validation targets): **DONE — committed.**
- Slice 4 (heavy capabilities: browser + media resumable downloads + fault-injection drills): **DONE — committed.**
- Slice 5 (商业导出槽 CSV/Excel + 独立构建拆包机 `exporter/`（`ygg-export`）+ 脱离母仓黑盒冒烟测试 + 文档收官): **DONE — committed & tagged v1.0.0.**
- Patch v1.0.1 (根系可靠性加固): **DONE — committed & tagged v1.0.1.**
- Slice 6A (v1.1 前半程: TLS 指纹 / Cookie 传递 / Media 统一流式网络 + 插件松绑 + AST 清晰化): **DONE — committed & tagged v1.1.0.**
- Slice 6B (v1.1 收官: Scheduler + `ygg site new` + `docs/PLUGIN_API.md`): **DONE — committed & tagged v1.1.0.**
- Slice 7 (Worker 线程池并发 `--concurrency` + 跨线程同站限速共享): **DONE — committed (`6ab7ce6`).**

## Slice 8 Completion Record（底座通用性封坑与 AI 零读源码接口固化）
- **1. 站点级代理策略 `proxy_mode`**
  - `contracts/plugin.py`：`SiteManifest` 新增可选 `proxy_mode: Literal["inherit", "direct"] = "inherit"`（纯 additive，既有 manifest 向后兼容；非法值拒绝加载）。
  - `capabilities/http.py`：`HTTPClient` 新增 `proxy_mode` 参数（默认 `"inherit"`）与只读属性 `.proxy_mode`。`direct` 时：`self._mounts = {}`（忽略 `YGG_HTTP_PROXY`/`YGG_HTTPS_PROXY` 及显式代理参数），`httpx.Client(..., trust_env=False)`（不读系统 `HTTP_PROXY`/`HTTPS_PROXY`）；curl_cffi 路径（`request`/`stream_get` 的 `impersonate`）传 `proxies={"http": "", "https": "", "all": ""}`，令 libcurl `CURLOPT_PROXY=""` 真正关闭其自读的环境代理。`inherit` 无显式代理挂载时 impersonate 调用签名零变化（兼容严格签名的旧 fake）。
  - `runtime/plugin_loader.py`：`build_capability_context` 构建 `HTTPClient` 时传入 `proxy_mode=manifest.proxy_mode`。
  - `sites/douban_rank/manifest.yaml`：补充 `proxy_mode: direct` 示范（`capabilities` 等其余字段未动）。
  - 附带加固：`plugin_loader` 将站点加载为合成包 `_ygg_site_<site_id>`，支持 `connector.py` 通过标准相对导入（`from .rank import ...`、`from . import _common`）拆分 action 子模块（母仓与 `ygg-export` 导出包均可用；每次加载清理旧子模块缓存避免跨 tmp 目录串扰，不污染 `sys.path`）。
- **2. Watch 原始快照自动落盘 + 时间戳修正**
  - `runtime/workers/_dispatch.py`：新增 `persist_plugin_artifacts(artifacts, *, artifact_store, task, event_store, now=None)` —— 已落盘文件校验、附带原始字节缺失时经 `ArtifactStore.save` 写入、缺失字节时写 `warning` 级 `custom` 事件不静默、按 `artifact_id` 去重发 `artifact_saved` 审计事件并返回落盘 `Artifact` 列表；`persist_plugin_result` 新增可选 `artifact_store` 参数（不传时行为与旧版完全一致，GraphWorker / 导出包零回归）。
  - `workers/watch/watch.py`：`load_and_assemble` 注入基于 `ArtifactStore.save` 的 `ctx.artifact_writer` 回调（仅当 manifest 声明 `artifact_writer` 时暴露给 `ctx`，保留门控）；插件返回后自动对 `writer_saved + result.artifacts` 合并去重落盘，并维护 `self.last_artifacts`（lite 模式含自身抓取的原始 artifact）。`ctx.artifact_writer` 调用瞬间即落盘原始字节，故 full 模式解析为 0 条或后续解析抛异常也不丢原始现场。
  - 时间戳修正：`mark_succeeded` 使用完成时刻（有注入 `clock` 时取 `clock()`；无 `clock` 且显式传 `now` 时用固定 `now` 保持确定性测试；默认取完成时真实 UTC `now`），不再复用任务启动前旧 `now`。
- **3. 单站即时体检 `ygg site test`**
  - 新增 `src/yggdrasil/runtime/site_test.py`（纯 Python、无 Typer 耦合，供未来 `ygg ui` 直接调用）：`run_site_test(...) -> SiteTestReport` 与 `resolve_action_target(...)`。
  - 执行状态全部放在临时目录内的隔离 `TaskStore`/`RecordStore`/`EventStore`（`TemporaryDirectory`，结束关闭连接并清理），正式 `data_dir` 下的 `tasks.db`/`records.db`/`events.db` 完全不被打开或创建；幂等键带 UUID，不受时间桶去重限制、同一时刻可重复执行。
  - 默认 action 取显式参数 → `schedules[0].action` → `export.entry_action`；匹配 schedule 时带入其 `target_url`/`params`/`worker`；按真实 `manifest.proxy_mode`、限速与能力门控运行对应 Worker。原始快照存入标准 `<data_dir>/artifacts`，`--save-debug` 额外写 `<data_dir>/debug/*.json`。
  - `runtime/cli.py`：注册 `ygg site test <site_id> [action] [--action/-a ACTION] [--save-debug]`（位置参数与 `--action` 均支持；usage 显示 `[action]`），打印状态/耗时/记录总数/前 5 条摘要（`entity_key`/`title`/关键指标）/快照路径/debug 路径，失败退出码 1。
- **4. 官方离线测试工具包与 AST 审计**
  - 新增 `src/yggdrasil/testing.py`：`FakeResponse`（支持 bytes/str/dict/list，`.content/.text/.json()/.iter_content`）、`FakeHTTPTransport`（FIFO `.add`/`.queue`、未命中 404、`.calls`/`.requests` 记录含 `proxies`/`impersonate`；同时实现 `.request`/`.get` 支持 curl_cffi impersonate 路径与 `.handle_request` 支持直接作 httpx transport）、`make_test_context(...)`（真实 `GatedCapabilityContext` + 能力门控，默认 no-op sleeper 与内存 `artifact_writer`）、`run_watch_once(...) -> WatchRunResult`（复用同一 `tmp_path` 跨轮保留差分库，每次关闭 SQLite 连接，返回 `succeeded`/`records`/`all_records`/`diff_count`/`graph_tasks`/`artifacts`/`artifact_paths`/`http`）。
  - `tests/architecture/_linter.py`：`sites/*/tests/` 映射为独立 `site_tests` 层（放行 `yggdrasil.testing`、`pytest`、`httpx`、运行时模块）；`yggdrasil.testing` 加入 `contracts`/`capabilities`/`storage`/`runtime`/`sites` 的禁止列表；顺带把 `mod in forbidden` 精确匹配升级为包前缀匹配（堵上 `from yggdrasil.storage.task_store import ...` 子模块绕过漏洞）。
- **5. 文档与 README**
  - `docs/PLUGIN_API.md` 重写为 213 行（≤220 行）：平台目录 + action 子文件规范与轻路由示例、`manifest.yaml` 全字段（含 `proxy_mode`/`schedules`/`capabilities`）、`ctx` 能力与 `HTTPResponse` 解析注意点、`Record`/`Artifact`（`ctx.artifact_writer` + `PluginResult.artifacts`）标准构造、可直接复制的 `yggdrasil.testing` 测试模板（含 `impersonate="chrome"` 与三轮差分断言）、精确 AST 放行/禁止边界表、拆包边界说明。
  - `README.md`：补充 `ygg site test`、`proxy_mode`、Watch 快照落盘与 `yggdrasil.testing` 简介。
- **测试与全量验证（Conda env `Yggdrasil`）**
  - 新增测试文件：`tests/capabilities/test_http_proxy_mode.py`、`tests/runtime/test_watch_artifacts_and_time.py`、`tests/runtime/test_site_test.py`、`tests/test_testing_toolkit.py`；更新 `tests/architecture/test_import_boundaries.py`。覆盖 direct 绕过 httpx/系统/curl_cffi 代理、Watch `PluginResult.artifacts` 落盘与事件去重、时钟步进完成时间、site test 隔离/去重豁免/CLI 三种参数形式与 `--save-debug`/失败退出码、多文件相对导入跨目录刷新、`FakeHTTPTransport` 双路径与差分三轮断言、AST testing 边界与子模块前缀拦截。
  - `ruff check src sites tests` → **All checks passed!**
  - `pytest -q` → **247 passed in ~23.5s**（含 `tests/architecture/` AST 审计与 `tests/export/` 黑盒冒烟）。
    注：本沙箱环境下 Windows 系统临时目录 `C:\Users\14836\AppData\Local\Temp\pytest-of-14836` 及仓库 `.pytest_cache` 存在 ACL 拒绝访问（属环境权限遗留，非代码问题）；全量验证使用 `TEMP`/`TMP`/`TMPDIR` 指向工作区可写目录并加 `-p no:cacheprovider --basetemp=<可写目录>` 执行通过（验证后已清理该临时目录）。正常终端下直接 `pytest -q` 即可。
  - CLI 冒烟：`ygg --help`、`ygg site test --help`（usage 为 `ygg site test [OPTIONS] {site_id} [action]`）正常。
- Scope respected：改动均在允许清单内（manifest 契约位于 `contracts/plugin.py`；单站辅助模块为 `runtime/site_test.py`；未改 `storage/`、`graph`/`media` worker、`exporter/`、`docs/rules/`）；未执行 Git 提交。

## Patch v1.0.1 Completion Record
- `pyproject.toml` — version bumped to `1.0.1`; all dependency constraints tightened with upper bounds (e.g., `pydantic>=2.5,<3`, `httpx>=0.27,<1`).
- `src/yggdrasil/storage/task_store.py`:
  - `enqueue()` now wraps check-and-insert in `BEGIN IMMEDIATE` transaction, eliminating the race window between SELECT and INSERT under concurrent callers.
  - `renew_lease()`, `mark_succeeded()`, `mark_failed()` now use atomic conditional UPDATE (`WHERE status='leased' AND lease_owner=?`) with `cursor.rowcount == 1` check, raising `LeaseOwnershipError` on mismatch. Eliminates the check-then-act race completely.
- `src/yggdrasil/runtime/workers/watch/watch.py`:
  - Derived graph task idempotency key upgraded from `watch:{site_id}:{entity_key}` to `watch:{site_id}:{entity_key}:{content_hash}`, so a second content change produces a different key and is NOT deduplicated.
- `src/yggdrasil/runtime/workers/media/media.py`:
  - `MediaWorker.__init__` accepts injectable `clock: Callable[[], datetime]` (default `datetime.now(UTC)`).
  - `_renew_lease()` closure now calls `self._clock()` on each renewal, ensuring fresh UTC time — never a stale start-time.
- `src/yggdrasil/runtime/plugin_loader.py`:
  - `browser` import moved inside `if "browser" in manifest.capabilities:` block (native lazy import); `_patch_plugin_loader()` hack removed from exporter.
  - Added `_validate_site_id()` — rejects `..`, path separators, and non-identifier characters in `site_id`.
- `src/yggdrasil/exporter/planner.py`:
  - `ExportPlan` now carries `entry_action` and `extra_assets` from manifest.
  - `plan_export()` validates `site_id` before any filesystem access.
- `src/yggdrasil/exporter/builder.py`:
  - Removed `_patch_plugin_loader()` (no longer needed — plugin_loader now has native lazy browser import).
  - `_render_main()` uses `plan.entry_action` instead of hardcoded `fetch_page`/`poll`.
  - `_render_pyproject()` writes reasonable version constraints (e.g., `>=2.5,<3`) instead of `>=0`.
- `docs/spec.md` — Added section 2.3 "Execution Semantics — At-least-once (至少一次)" documenting the at-least-once guarantee, idempotency expectations, and TaskStore atomicity.
- Tests added:
  - `tests/storage/test_task_store.py`: `test_concurrent_enqueue_same_key_inserts_exactly_once` (8 threads, same key → exactly 1 row); `test_stale_lease_cannot_overwrite_newer_lease` (fencing proof).
  - `tests/runtime/test_watch_worker.py`: `test_watch_content_hash_idempotency_key` (same entity changing content twice → 2 distinct graph tasks).
  - `tests/runtime/test_media_worker.py`: `test_media_lease_renewal_uses_fresh_clock` (stepping clock proves lease extension uses fresh time).
  - `tests/export/test_exporter.py`: `test_export_respects_custom_entry_action`, `test_export_passes_extra_assets`, `test_export_rejects_invalid_site_id`, `test_export_pyproject_has_reasonable_version_constraints`.
  - `tests/runtime/test_plugin_loader.py`: `test_invalid_site_id_rejected` (path traversal & slashes rejected).
- Verification (Conda env `Yggdrasil`): `ruff check src tests` → **All checks passed**; `pytest -q` → **all green** (includes AST boundary audit + export black-box smoke tests).

## Slice 6A Completion Record (v1.1 前半程 — 防改底座能力补齐 + 插件松绑)
- `capabilities/http.py`:
  - TLS 指纹伪装：`get` / `request` / `stream_get` 新增可选参数 `impersonate: str | None = None`（如 `"chrome"`）。传入时在方法内部**延迟导入** `curl_cffi.requests`（模块顶层零 import），未安装时抛清晰 `RuntimeError`；同样走统一的代理、限速、重试、熔断器与敏感头脱敏。为支持全离线单测，`HTTPClient.__init__` 新增可注入 `impersonate_transport`（mock impersonate caller），测试不连外网。
  - 统一流式接口：新增 `stream_get(url, headers=..., cookies=..., impersonate=..., chunk_size=...)`，自动复用代理 / Cookie / 限速 / 熔断器，返回 `StreamedResponse`（状态码 + 脱敏响应头 + 分片字节迭代器），供 Media 断点续传复用；`StreamedResponse` 结构性满足 media 的 `RangeDownload` 协议。
- `capabilities/browser.py` 会话交接（Browser <-> HTTP）：
  - `BrowserBackend` Protocol、`BrowserPage`、`PlaywrightBrowserBackend`、`FakeBrowserBackend` 与 `BrowserCapability` 门面均新增 `export_cookies() -> dict[str, str]` 与 `set_cookies(cookies: dict[str, str])`；Playwright 真实后端在 `open_page` 时把 Cookie 注入 browser context（best-effort，不阻断导航）。
  - `contracts/capabilities.py` 新增 `BrowserCookiePort` Protocol 形式化该交接契约（additive）。
- `MediaWorker` 复用统一网络能力：`__init__` 新增 `sites_dir` / `http_client` / `credentials` / `sleeper`；未显式注入自定义 `RangeTransport`（即 `downloader is None`）时，经 `plugin_loader` 加载该站点配置并复用其门控后的代理、认证凭证与 `HTTPClient.stream_get`（`_StreamGetTransport` 桥接），零破坏性回归（既有注入 mock `RangeTransport` 的测试不受影响）。
- 插件松绑与 AST 清晰化：
  - `runtime/plugin_loader.py`：`mode: full` 时 `parser.py` 变为可选（无则 `parser=None` 正常加载），`lite` 仍强制要求 `parser.py`。
  - `exporter/planner.py`：media worker 导出补齐 `downloader.py` + `binary.py`（修复此前 media 包 `__init__` 导入却未随包导出的隐患）；导出无 `parser.py` 的 `full` 插件正常运行。
  - `docs/rules/10-architecture.md` + `tests/architecture/`：明确放行纯内存计算标准库（`hashlib` / `hmac` / `base64` / `re` / `json` / `urllib.parse` 等），拦截网络/数据库/子进程 IO（`httpx` / `curl_cffi` / `requests` / `urllib.request` / `playwright` / `sqlite3` / `subprocess` 等），并补充对应 AST 放行与拦截测试。
- Tests added:
  - `tests/capabilities/test_http.py` — impersonate 经 mock transport 路由、缺失 curl_cffi 抛清晰 RuntimeError、impersonate 响应头仍脱敏、`stream_get`（httpx + impersonate）返回脱敏分片信封。
  - `tests/capabilities/test_browser.py` — FakeBrowser Cookie 往返、Browser→HTTP 交接后请求 Cookie 头存在而响应头严格脱敏、`BrowserCookiePort` Protocol 匹配。
  - `tests/runtime/test_media_worker.py` — 无注入 transport 时 MediaWorker 复用 `HTTPClient.stream_get` 完成下载。
  - `tests/runtime/test_plugin_loader.py` — full 无 parser.py 正常加载（parser=None）、lite 缺 parser.py 仍报错。
  - `tests/export/test_exporter.py` — 无 parser.py 的 full 插件导出干净、media worker 导出含 helper 模块、media 包在干净子进程导入通过。
  - `tests/architecture/test_import_boundaries.py` — 纯内存 stdlib 放行 + requests/curl_cffi/subprocess/playwright 拦截。
- Verification (Conda env `Yggdrasil`): `ruff check src tests` → **All checks passed**; `pytest -q` → **178 passed in ~11.5s** (含 `tests/architecture/` AST 边界审计与 `tests/export/` 黑盒冒烟)。
- Scope respected: 未编写 Scheduler、未新增 `ygg site new`、未写 `PLUGIN_API.md`；未破坏既有 AST 架构红线；`contracts/` 仅 additive 扩展；`storage/`、`workers/watch`、`workers/graph` 源码未改。

## Slice 7 Completion Record (Worker 线程池并发 + 跨线程同站限速共享)
- `capabilities/rate_limit.py`：
  - `TokenBucketRateLimiter.acquire()` 改为持锁 refill + 检查消费 + 锁外睡眠 + 重新持锁复核的循环，彻底消除多线程醒后超额透支（token 不会为负）；非法 `tokens <= 0` 明确报错。
  - `ConcurrencyLimiter.release()` 防护不匹配释放（负计数抛 `RuntimeError`）并改 `notify_all()`；`Condition` 本身保证多线程语义安全。
- `capabilities/retry.py`：`CircuitBreaker` 全部状态读写/迁移由 `threading.RLock` 串行化（`state` / `before_request` / `record_result` / `_trip` / `_reset`），共享 breaker 在多线程下仅允许一个 half-open 探测、不丢失败计数。
- `runtime/plugin_loader.py`：
  - 新增线程安全 `SiteLimiterRegistry`（`threading.Lock` 按 `site_id` 缓存同一 `SiteLimiters(RateLimiter, CircuitBreaker)` 实例，不同站点互不干扰）与 `SiteLimiters` 数据类；能力模块延迟导入，保持导出包裁剪兼容。
  - `build_capability_context` / `load_and_assemble` 新增可选 `site_limiter_registry`；当注册表存在时，把共享 `RateLimiter` / `CircuitBreaker` 绑定到 `HTTPClient`、`rate_limit` 与 `retry` 能力，保证跨线程同站 `requests_per_minute`、`max_concurrency` 与熔断状态完全一致。
  - 新增 `set_active_site_limiter_registry` / `reset_active_site_limiter_registry`（`ContextVar` 线程/上下文局部），供线程池自动向既有 Worker 注入共享注册表，Worker 源码零改动。
- `runtime/runner.py`（新增）：`run_worker_pool(worker_type, data_dir, sites_dir, *, concurrency=1, max_tasks=None, once=False, ...)` 返回 `PoolStats(processed, succeeded, failed)`。
  - `concurrency == 1`：直接走原轻量单线程逻辑（行为与既有 CLI 一致）。
  - `concurrency > 1`：`ThreadPoolExecutor(max_workers=concurrency)`；每线程独立 `TaskStore` / `RecordStore` / `EventStore` 连接（初始化前串行建表+WAL，避免 Windows 并发初始化锁冲突），唯一 `lease_owner=f"{worker_type}-pid<pid>-t<index>"`；共享 `SiteLimiterRegistry`、线程安全 `_TaskQuota` 剩余配额计数器与 `stop_event`；捕获 `KeyboardInterrupt` 时置位 `stop_event` 并等待在途任务收尾。
- `runtime/cli.py`：`ygg run` 新增 `--concurrency` / `-c`（默认 `1`，`min=1`），接入 `run_worker_pool` 并输出 `processed/succeeded/failed`；`README.md` 补充 `ygg run --worker watch -c 4` 并发示例与同站限速说明。
- Tests added (`tests/runtime/test_concurrency.py`, 14 项，全离线)：`threading.Barrier` 证明两个不同站点真并发；4 线程抢 4 条 `max_concurrency: 1` 同站任务时活跃请求严格 `<= 1` 且不重不漏成功；共享熔断器跨线程 trip/fast-fail；`max_tasks` 精确配额与唯一 `lease_owner` 正则校验；`stop_event` 优雅收尾；TokenBucket / ConcurrencyLimiter / CircuitBreaker / `SiteLimiterRegistry` 多线程安全；`ygg run --worker watch -c 2` CLI 端到端与非法并发参数拒绝。
- Verification (Conda env `Yggdrasil`): `ruff check src sites tests` → **All checks passed**; `pytest -q` → **219 passed in ~16s**（含 `tests/architecture/` AST 边界审计与 `tests/export/` 黑盒冒烟）；`ygg run --help` 显示 `--concurrency/-c`。
- Scope respected: 未引入 asyncio、未改插件接口；`contracts/`、`storage/`、`exporter/`、`sites/` 与 `workers/**` 零改动，watch/graph/media 三个 Worker 仍互相零 import（AST 审计通过）；`README.md` / `HANDOFF.md` 已同步，等待用户确认后再提交 Git。

## Slice 6B Completion Record (v1.1 收官 — Scheduler + 脚手架 + AI 速查单)
- `contracts/plugin.py` — 新增 `ScheduleSpec`（`action` / `worker`(watch|graph|media) / `interval_seconds`(>=10) / `target_url` / `params` / `priority`(0..100) / `enabled`）与 `SiteManifest.schedules: list[ScheduleSpec] = []`（纯 additive，既有 manifest 向后兼容）。
- `runtime/scheduler.py` — 极简无状态定时发条：扫描 `sites_dir` 合法 manifest 的 `schedules`（仅 `enabled=True`），时间桶 `bucket = int(now.timestamp()) // interval_seconds`，幂等键 `sched:{site_id}:{action}:{bucket}`，经 `TaskStore.enqueue(dedupe_succeeded=True)` 派单——同周期重启十次不重复、跨周期自动派新单；零新数据库表。提供 `tick(now=...)` 与 `run_loop(max_ticks=, poll_interval=, clock=, sleeper=)`（时钟 / sleeper 全注入，零真实 `time.sleep()`）。
- `runtime/cli.py` — 新增 `ygg schedule run [--once | --max-ticks N] [--poll-interval 5]`（与 `ygg run --worker ...` 组合说明）与 `ygg site new <site_id> --mode <lite|full> --worker <graph|watch|media> [--force]`（严格校验 `site_id` 拒绝路径穿越，生成合规 `manifest.yaml` + 最小 `parser.py`(lite) / `connector.py`(full，不生成多余 parser 空壳) + 离线单测骨架 `tests/test_<site_id>.py`）。
- `docs/PLUGIN_API.md` — AI 百行上下文压缩速查单（中文、≤150 行）：新建命令、目录结构(lite vs full)、`manifest.yaml` 全字段(含 `schedules` 与 `export`)、`ctx` 全部能力签名(`http` 含 `impersonate`/`cookies`/`stream_get`、`browser` 含 `export_cookies`、`auth`、`artifact_writer`)、`PluginResult`、AST 禁令与纯计算放行清单、`ygg-export` 拆包命令、极简 lite/full 核心示例。
- Tests added:
  - `tests/runtime/test_scheduler.py` — 注入时钟验证同桶重复 tick 自动去重、跨入下一周期自动派新单、`enabled=False` 跳过、CLI `ygg schedule run --once`。
  - `tests/runtime/test_site_new.py` — `tmp_path` 验证 `ygg site new` 生成 lite/full 插件均可经 `plugin_loader` 加载、通过 AST 边界审计、拒绝非法 `site_id`（`../bad`）与非法 mode。
- `pyproject.toml` 版本同步为 `1.1.0`；`README.md` / `docs/spec.md`（manifest `schedules` + 调度器 2.4 节）/ `HANDOFF.md` 同步收官。
- Verification (Conda env `Yggdrasil`): `ruff check src tests` → All checks passed; `ygg --help` / `ygg site --help` / `ygg schedule --help` OK; `pytest -q` 全绿（含 `tests/architecture/` AST 审计）。
- Scope respected: 未编写复杂后台守护进程 Supervisor 或 GUI；未破坏既有 AST 架构红线；`contracts/` 仅 additive；`storage/`、`workers/*` 源码未改。

## Slice 5 Completion Record
- `src/yggdrasil/storage/sinks/csv_sink.py` — `CsvSink`（纯 stdlib `csv`）：将 `Record` 列表展平写入 CSV，强制 `encoding="utf-8-sig"`（Windows Excel 双击中文不乱码），自动收集字段表头并保留核心元信息列（`entity_key`、`extracted_at` 等）。
- `src/yggdrasil/storage/sinks/excel.py` — `ExcelSink`：`openpyxl` 仅在 `write()` 内延迟 import（未装 `[excel]` 组抛清晰 `RuntimeError`，不破坏无 Excel 环境导入）；首行加粗表头、冻结首行、自适应列宽。
- `src/yggdrasil/storage/sinks/__init__.py` — 导出 `CsvSink` / `ExcelSink`，`Sink` Protocol 扩展。
- `src/yggdrasil/exporter/planner.py` — 依赖解析与裁剪规划器：读取校验 `manifest.yaml`，结合 `export` 配置与 `--sink`/`--worker` 覆盖，精确计算最小文件拷贝清单 + 最小三方依赖清单（永远含 `contracts/` 与最小核心存储；仅含 `manifest.capabilities` 声明的能力模块；仅含目标所用那 1 个 Worker + `_dispatch.py` + `plugin_loader.py`；仅含选定 Sink 文件；仅含目标站点目录）。硬黑名单彻底屏蔽 `.env`/`.env.*`/`.git`/`tests/`/`__pycache__/`/`*.pyc`/`*.db`/`*.sqlite*`/`*.cookies`/`cookies.json`/`logs/`/`.ygg_data/`。
- `src/yggdrasil/exporter/builder.py` + `_main_template.py` — 独立项目生成器：精简 `pyproject.toml`（仅最小依赖）、单文件 `main.py`（`--url`/`--out`/`--data-dir`/`--dry-run`/`--mock-file`，运行指定站点插件并经选定 Sink 输出 CSV/Excel/Markdown/JSONL）、精简 `.env.example`、自动交付说明 `README.md`（仅当声明 `browser`/`external_bins` 时附环境准备提示）、审计清单 `export_manifest.json`。同时重写裁剪后的 `runtime/workers/__init__.py`、`storage/sinks/__init__.py`，并把 `plugin_loader.py` 的 `browser` 改为延迟 import（保证未声明 `browser` 的裁剪包也能干净导入）。
- `src/yggdrasil/exporter/cli.py` + `__main__.py` — `ygg-export <site_id> --out <dir> [--sink csv|excel|markdown|jsonl] [--worker watch|graph|media] [--overwrite] [--plan-only]`，亦支持 `python -m yggdrasil.exporter`。
- `pyproject.toml` — 新增 CLI 入口 `ygg-export = "yggdrasil.exporter.cli:app"`；`openpyxl`/`playwright`/`yt-dlp` 仍只在可选依赖组，绝不进核心依赖。
- `tests/storage/test_sinks.py` — 补齐 CSV（BOM + 表头自动收集 + 元信息列）与 Excel（加粗/冻结/可重开）测试。
- `tests/export/test_exporter.py` — 全离线黑盒：`target_static_html --sink csv` 与 `target_paginated_api --sink excel` 裁剪精准度断言（无 `browser.py`、无未用 Worker、无其他站点、无 `tests/`、无多余三方依赖）；`.env`/`cookies.json`/`leak.sqlite` 安全防泄露断言；真·脱离母仓 `subprocess` 黑盒运行（干净环境 `sys.path` 仅指向导出包 `src/`，断言 `yggdrasil.__file__` 位于导出目录内，`main.py --help` + 挂载离线 MockTransport 跑通完整采集并产出可读 `.csv` 与 `.xlsx`）。
- `README.md` — 中文快速上手指南（环境激活、`ygg` 日常用法、新建站点插件、`ygg-export` 商业拆包交付、全量测试）。
- Verification (Conda env `Yggdrasil`): `pip install -e ".[http,excel,dev]"` OK; `ruff check src tests` → **All checks passed**; `ygg --help` → prints `enqueue`/`run`/`status`/`site`; `ygg-export --help` → prints `site_id`/`--out`/`--sink`/`--worker`/`--plan-only`; `pytest -q` → **150 passed in ~8s** (含 `tests/architecture/` AST 审计与 `tests/export/` 黑盒冒烟)。
- Scope respected: 未改 `contracts/`、`capabilities/`、`runtime/` 源码与既有 `sites/`（`runtime/plugin_loader.py` 仅在导出包副本内被重写，母仓不动）；`openpyxl`/`playwright`/`yt-dlp` 绝不进核心依赖。

## Slice 4 Completion Record
- `src/yggdrasil/capabilities/browser.py` — dynamic browser capability, zero playwright at import time:
  - `BrowserBackend` Protocol (open_page / wait_for_selector / click / type_text / page_html / page_title /
    page_url / page_responses / close) + `BrowserPage` facade + `BrowserResponse` (sensitive headers redacted
    via `sanitize_headers`).
  - `PlaywrightBrowserBackend` — `playwright` imported ONLY inside `_ensure_started` (AST-audited: no
    module-level playwright import); clear `RuntimeError` when the `[browser]` extra is missing; proxy
    injection via `launch(proxy=...)`; per-page response interception with header redaction.
  - `FakeBrowserBackend` — fully-offline scripted backend (initial HTML + `after_clicks` transforms +
    intercepted responses + action log); tests never download Chromium.
  - `BrowserCapability` facade — proxy / timeout / extra-headers injection, `open_page()` and one-shot
    `render(wait_selector, click_selector)` (page always closed), context-manager support.
- `runtime/plugin_loader.py` — `build_capability_context` / `load_and_assemble` accept `browser_backend`
  (+ `browser_proxy`); declared `browser` is wrapped in a `BrowserCapability` (injected fakes stay fake),
  undeclared access still raises `CapabilityNotDeclaredError`.
- `runtime/workers/media/` — media workshop (worker isolation: imports ZERO from watch/graph):
  - `downloader.py` — `ResumableDownloader`: streaming chunked writes to `<store>/.parts/<task_id>.part`
    (part file keyed by TASK so retries always find the partial bytes); HTTP `Range: bytes=<offset>-` resume
    (handles a 200-restart when the server ignores Range); byte-count + SHA-256 verification BEFORE commit
    (the hasher is seeded from the existing part file so the digest covers the whole file); commit through
    `ArtifactStore.save` then `.part` cleanup; injectable `free_space_fn` disk head-room valve
    (`InsufficientDiskSpaceError`, non-retryable) + optional `max_file_bytes` cap; per-call `lease_renewer`
    keep-alive during chunk streaming; `RangeTransport`/`RangeDownload` Protocols + `HttpxRangeTransport`
    default (httpx imported lazily, injectable transport for offline tests).
  - `binary.py` — external binary executor abstraction: `BinaryRunner` Protocol + `SubprocessBinaryRunner`
    (subprocess imported lazily inside `run`) + `FakeBinaryRunner`; sites never import subprocess —
    `MediaWorker.run_binary` is the single call site for `yt-dlp`/`aria2`.
  - `media.py` — `MediaWorker`: claims only `worker_type="media"`; `run_once(now=...)` /
    `run_until_empty(max_tasks, now=...)`; downloads via task params (`url`, `content_type`,
    `expected_size`, `expected_sha256`), lands Artifact + Record (`media.file`) + `artifact_saved` event;
    failures classified (download errors retryable, disk exhaustion final).
- `runtime/cli.py` — `ygg run --worker media` wired (`watch | graph | media`); `ygg --help` /
  `ygg run --help` verified.
- `pyproject.toml` — optional group `media = ["yt-dlp>=2024.0"]` added; playwright stays OUT of core deps.
- Target C `sites/target_dynamic_browser/` (`full`, `workers:[graph]`, caps `[browser, rate_limit, retry]`):
  connector drives `ctx.browser` (open → `wait_for_selector("#items")` → `click("#load-more")` → rendered
  HTML) to reveal the full item list; no playwright import (AST-asserted in its offline test).
- Target D `sites/target_media_pipeline/` (`full`, `workers:[graph, media]`, caps `[http, rate_limit, retry]`):
  graph connector fetches the detail page via `ctx.http`, parses direct file links (size + SHA-256 + content
  type) and dispatches `worker_type="media"` tasks; media worker streams each file — first file interrupted
  at 50% then resumed via `Range` (first half never re-fetched), final SHA-256 verified, Artifact + Record
  landed; cross-workshop coordination purely via the TaskStore ledger.
- Tests: `tests/capabilities/test_browser.py` (fake-backend flows, header redaction, AST
  no-module-level-playwright, gating); `tests/runtime/test_media_worker.py` (full streaming download +
  part cleanup, mid-stream disconnect → byte-exact Range resume, lease heartbeat via counting store, disk
  valve → dead_letter without spin, SHA-256 mismatch, media-only claiming); target C/D offline tests under
  `sites/*/tests/`; `tests/integration/test_fault_injection.py` — five drills: (1) crash → lease expiry →
  Worker B reclaims → stale Worker A fenced by `LeaseOwnershipError`; (2) transient 503 → `retry_wait` at
  NOW+30 → success at backoff; (3) persistent 500 → `dead_letter` after max_attempts, no further claiming;
  (4) large-file mid-stream disconnect → `Range` resume + `renew_lease` heartbeat + byte-identical SHA-256;
  (5) disk-full valve (graceful dead_letter, no loop, no partial artifact) + 403×3 circuit-breaker
  fast-fail (breaker rejects before any transport call). All offline: `tmp_path` + mock transports +
  explicit UTC `now`; zero real network, zero `time.sleep()`.
- Verification (Conda env `Yggdrasil`): `ruff check src tests` → **All checks passed**; `ygg --help` /
  `ygg run --help` → prints `watch | graph | media`; `pytest -q` → **137 passed in ~4.8s** (includes
  `tests/architecture/` AST boundary linter — media/browser additions are boundary-clean — plus contracts,
  storage, capabilities, runtime, integration, and the two new targets).
- Scope respected: `contracts/`, `storage/`, `workers/watch`, `workers/graph` untouched; no `exporter/`
  logic written; playwright/yt-dlp never in core dependencies; sites never import playwright/subprocess.

## Slice 3 Completion Record
- `src/yggdrasil/runtime/workers/_dispatch.py` — shared *pure* helpers only (no worker classes,
  no cross-worker imports, no `BaseCrawler` god-class per 20-coding-standards.md):
  - `execute_plugin(mode, ...)` — dispatches `lite` (`parser.parse(artifact, raw_bytes)`) vs
    `full` (`connector.run(task, ctx)`); raises `ContractViolationError` on bad mode/missing module.
  - `persist_plugin_result(...)` — writes records (via injectable `record_writer`), converts
    `next_tasks` into full `Task` with `parent_task_id` set + `dedupe_succeeded=True` (graph
    traversal dedup + loop prevention), appends events.
  - `classify_error` / `mark_failed_safe` — classifies retryable (network/429/5xx/transient) vs
    non-retryable (404, undeclared capability, contract violation) and records via `TaskStore.mark_failed`.
- `src/yggdrasil/runtime/workers/graph/graph.py` — `GraphWorker`: claims only `worker_type="graph"`.
  `lite` fetches via gated `ctx.http`, persists via `ArtifactStore`, calls `parser.parse`;
  `full` calls `connector.run`. `run_once(now=...)` + `run_until_empty(max_tasks, now=...)`.
- `src/yggdrasil/runtime/workers/watch/watch.py` — `WatchWorker`: claims only `worker_type="watch"`,
  lite/full dual mode. Core **diff**: consults `RecordStore.latest(site_id, entity_key)` and only
  writes a record + appends `event_type="diff_detected"` on first sight or `content_hash` change;
  unchanged entities are skipped silently. On a *real change* it derives a `worker_type="graph"`
  task (cross-workshop dispatch purely via the `TaskStore` ledger — watch never imports graph).
  `run_once` / `run_until_empty`.
- Worker isolation: `watch` and `graph` live in separate subpackages and import **zero** from each
  other; both import only `runtime.workers._dispatch` (not a worker subpackage) — verified by
  `tests/architecture/` AST audit.
- `src/yggdrasil/runtime/cli.py` — unified `ygg` control plane: `--data-dir` (env `YGG_DATA_DIR`,
  fallback `./.ygg_data`) + `--sites-dir` (default `./sites`); `site list`, `enqueue`,
  `run --worker <watch|graph> [--once|--max-tasks N]`, `status` (per-status counts, total records,
  last 5 read-only events).
- Target A `sites/target_static_html/` (`lite`, `workers:[graph]`, caps `[http, rate_limit, retry]`):
  3 interlinked static-HTML pages; parser extracts content + outgoing links → graph traversal that
  crawls each page once and dedupes back-links (no infinite loop).
- Target B `sites/target_paginated_api/` (`full`, `workers:[watch]`, caps `[http, rate_limit, retry]`,
  manifest+connector+parser+schema): `next_cursor`-paginated JSON ranking API; watch diffing yields
  round1 = all-new diffs, round2 = 0 diffs, round3 = exactly 1 diff + 1 derived graph task.
- Both targets use only stdlib + `yggdrasil.contracts` (no `httpx`/`sqlite3`/etc.) — AST-audited.
- Tests: `tests/runtime/` (dispatch, graph worker incl. non-graph skip, watch worker 3-round diff,
  CLI end-to-end via Typer `CliRunner`) + `tests/integration/test_slice3_targets.py` (drives the
  shipped targets end-to-end). All offline (`httpx.MockTransport` + `tmp_path` + explicit UTC
  `now`; zero real network, zero `time.sleep()`).
- Verification (Conda env `Yggdrasil`): `ruff check src tests` → **All checks passed**;
  `ygg --help` → prints `enqueue`/`run`/`status`/`site`; `pytest -q` → **115 passed in ~3.3s**
  (includes `tests/architecture/` AST boundary linter + `tests/contracts/` + storage + caps).
- Scope respected: no Playwright/browser capability, no `workers/media`, no `exporter/`;
  `contracts/` and `storage/` untouched; `capabilities/` untouched.


## Slice 2 Completion Record
- `src/yggdrasil/capabilities/proxy.py` — proxy read ONLY from `YGG_HTTP_PROXY`/`YGG_HTTPS_PROXY`
  env vars or explicit config (never hardcoded); `sanitize_headers()` redacts
  `Authorization`/`Cookie`/`Set-Cookie`/`Proxy-Authorization`/`x-api-key`/etc.
  before any headers hit disk (40-security.md).
- `src/yggdrasil/capabilities/rate_limit.py` — site-isolated token-bucket
  (`requests_per_minute`) + counting-semaphore concurrency (`max_concurrency`).
  Injectable `clock` + `sleeper`; tests run with zero real `time.sleep()`.
- `src/yggdrasil/capabilities/retry.py` — exponential backoff (`base*2**(n-1)`,
  capped, deterministic `jitter=0.0`), retryable (429/5xx, transport) vs
  non-retryable (404) classification; `CircuitBreaker` trips after N consecutive
  403/429/401 (auth) → `open` (fast-fail) → cooldown → single `half-open` probe
  → close/reopen.
- `src/yggdrasil/capabilities/http.py` — `httpx` wrapped lazily (loads without the
  `[http]` group; never imports playwright/browser/storage). Chains proxy +
  rate_limit + retry + breaker; accepts an injectable `httpx.BaseTransport`
  (tests mount `httpx.MockTransport`, fully offline). Returns normalized
  `HTTPResponse` (`url`, `status_code`, sanitized `headers`, `content`, `etag`,
  `content_type`).
- `src/yggdrasil/capabilities/auth.py` — `CredentialProvider` reads ONLY from
  env vars or an injected mapping / file path; no secrets written to source.
- `src/yggdrasil/runtime/plugin_loader.py` — loads `manifest.yaml` → `SiteManifest`
  by `site_id` from a given `sites_dir`; dynamically loads `parser.py` (always)
  and `connector.py` (`mode: full`) via `importlib` (NO static `sites.*` import).
  `build_capability_context` wires real capability instances + an injected
  `artifact_writer` callback (dependency inversion) into a gated context;
  undeclared capabilities still raise `CapabilityNotDeclaredError`.
- `contracts/capabilities.py` — **minor additive extension**: `GatedCapabilityContext`
  now accepts an optional `providers` map (name → factory) so the runtime can inject
  real instances while still gating undeclared access. Fully backward-compatible;
  existing placeholder behaviour and all prior tests unchanged. (Reported per
  instruction; no other contracts touched.)
- `tests/capabilities/` (proxy, rate_limit, retry, http, auth) + `tests/runtime/test_plugin_loader.py`
  — all offline & deterministic (`tmp_path` + `httpx.MockTransport` + injected
  clock/sleeper; zero real network, zero real `time.sleep()`). Covers proxy config
  + header redaction, exact token-bucket cadence, backoff & 403/429 breaker trips,
  full HTTP chain, credential injection, legal lite/full loading, missing-file
  errors, and capability gating allow/deny.
- Verification (Conda env `Yggdrasil`): `pip install -e ".[http,dev]"` OK;
  `ruff check src tests` → **All checks passed**; `pytest -q` → **100 passed in ~1.8s**
  (includes `tests/architecture/` AST boundary linter + `tests/contracts/`).
- Scope respected: no workers/watch|graph|media, no full CLI commands, no Playwright
  browser capability, no exporter/. storage/ and sites/_template/ untouched except
  reading; contracts/ extended only additively as reported above.

## Slice 1 Completion Record
- `src/yggdrasil/storage/task_store.py` — `TaskStore` (SQLite WAL):
  - 4 mandatory PRAGMAs (`journal_mode=WAL`, `busy_timeout=5000`, `synchronous=NORMAL`, `foreign_keys=ON`).
  - `enqueue` idempotency: active tasks (`pending`/`leased`/`retry_wait`) always deduplicated; `succeeded` tasks deduplicated only when `dedupe_succeeded=True`.
  - `claim_next` runs inside a single `BEGIN IMMEDIATE` transaction: first reclaims this `worker_type`'s expired leases (dead-letter when `attempt >= max_attempts`, else back to `pending`), then claims one task ordered by `priority ASC, next_run_at ASC, created_at ASC`.
  - `renew_lease` / `mark_succeeded` / `mark_failed` strictly fence on `lease_owner` (raise `LeaseOwnershipError` on mismatch). `mark_failed` uses exponential backoff `min(base_delay * 2**(attempt-1), max_delay)` with deterministic `jitter=0.0` mode, dead-letter isolation, and 1000-char error truncation.
  - `get_task`, `list_tasks`, `count_by_status`, `count_all` read helpers. All time methods accept injectable UTC `now`.
- `src/yggdrasil/storage/artifact_store.py` — `ArtifactStore`: writes raw bytes under
  `<site_id>/<YYYY-MM-DD>/<sha256[:2]>/<artifact_id>.<ext>`, computes SHA-256 + byte_size,
  returns `Artifact` with a relative POSIX `storage_uri` (no drive letter / absolute path);
  `read_bytes` guards against `..` traversal and absolute-path escapes.
- `src/yggdrasil/storage/record_store.py` — `RecordStore` (save + `latest(site_id, entity_key)`
  + `list_by_site`) and `EventStore` (append-only `append` + filtered `query`, no scheduling logic).
- `src/yggdrasil/storage/sinks/` — `Sink` Protocol + pure-stdlib `JsonlSink` and `MarkdownSink`
  (`ExcelSink` deferred to Slice 5; no `openpyxl` introduced).
- `tests/storage/` — offline deterministic tests (all `tmp_path`, zero `time.sleep()`):
  - `test_baseline_a_idempotency_and_priority`, `test_baseline_b_exponential_backoff_and_dead_letter`,
    `test_baseline_c_lease_expiration_and_fencing` (hand-calculated baselines).
  - Concurrency test: 4 worker threads each holding an independent SQLite connection claim the
    same 12-task batch — every task claimed exactly once, no lock errors.
  - `ArtifactStore` (relative path + traversal safety), `RecordStore`, `EventStore`,
    `JsonlSink`/`MarkdownSink` unit tests.
- Verification (Conda env `Yggdrasil`): `ruff check src/yggdrasil/storage tests/storage` →
  **All checks passed**; `pytest -q` → **45 passed in ~1.4s** (includes `tests/architecture/`
  AST boundary linter, which confirms the new storage modules are import-boundary clean).
- Scope respected: contracts/ interfaces untouched; no capabilities/runtime/exporter/sites edits.

## Slice 0 Completion Record
- `pyproject.toml`: src-layout, package `yggdrasil`, CLI `ygg`, Python >= 3.11.
  Core deps: `pydantic`, `pyyaml`, `typer`. Optional groups: `http` (httpx, curl-cffi),
  `browser` (playwright), `excel` (openpyxl), `dev` (pytest, ruff).
- `src/yggdrasil/` skeleton: `contracts/`, `capabilities/`, `storage/`, `runtime/`, `exporter/`.
- `contracts/` fully implemented: `errors.py`, `task.py`, `event.py`, `artifact.py`,
  `record.py`, `plugin.py` (SiteManifest/PluginResult/TaskSpec/EventSpec), `capabilities.py`
  (CapabilityContext Protocol + `GatedCapabilityContext` raising `CapabilityNotDeclaredError`).
- Minimal CLI placeholder: `ygg --help` runs cleanly.
- `sites/_template/` sample: `manifest.yaml` + minimal `parser.py`.
- `tests/architecture/_linter.py` + `test_import_boundaries.py`: pure-stdlib AST import-boundary
  linter enforcing `docs/rules/10-architecture.md` (all 6 layers + worker isolation + sites
  forbidden deps). Includes Baseline D negative tests (temporary violating code intercepted).
- `tests/contracts/test_capability_gating.py`: manifest validation + Baseline D runtime fence.
- Verification (Conda env `Yggdrasil`): `pip install -e ".[dev]"` OK, `ygg --help` OK,
  `pytest -q` → **21 passed in 0.62s**.
- Scope respected: NO SQLite TaskStore, HTTP client, Playwright, or Exporter logic written.

## Planned Slice Roadmap
- **Slice 1**: `storage/` layer — SQLite WAL `TaskStore` (Baselines A, B, C), `ArtifactStore`, `RecordStore`, and minimal sinks (`sqlite`, `json`, `markdown`).
- **Slice 2**: `capabilities/` layer — `http` (`httpx` + proxy + retry + rate_limit + circuit breaker), `CapabilityContext` gated proxy, and `plugin_loader`.
- **Slice 3**: `runtime/` — Minimal CLI (`ygg`), `Graph` & `Watch` workers, validated with Target A (static HTML) and Target B (paginated JSON API).
- **Slice 4**: Heavy capabilities (`browser` via Playwright, `media` worker + resumable download), validated with Target C (dynamic page) and Target D (large file + cross-worker dispatch) + fault-injection suite.
- **Slice 5**: `exporter/` commercial packager + Excel/CSV sinks + clean-environment export smoke test. ✅ DONE

## Active Slice Scope (Next: Slice 5)
- Slice 4 (now complete) touched: `src/yggdrasil/capabilities/browser.py`, `src/yggdrasil/runtime/plugin_loader.py`,
  `src/yggdrasil/runtime/workers/media/**`, `src/yggdrasil/runtime/cli.py`, `pyproject.toml` (media extra only),
  `sites/target_dynamic_browser/**`, `sites/target_media_pipeline/**`, `tests/capabilities/**`,
  `tests/runtime/**`, `tests/integration/**`, `HANDOFF.md`.
- Forbidden in Slice 4 (respected): no `exporter/` logic; `contracts/`, `storage/`, `workers/watch`,
  `workers/graph` untouched; playwright/yt-dlp never added to core dependencies; sites never import
  playwright/subprocess/httpx.
- Next (Slice 5): `exporter/` commercial packager + Excel/CSV sinks + clean-environment export smoke test.

## Acceptance Criteria for Slice 0
1. `pip install -e ".[dev]"` succeeds inside Conda env `Yggdrasil`. ✅
2. `pytest -q` passes all contract tests and AST boundary tests (including negative tests proving forbidden imports are caught). ✅ (21 passed)
3. `ygg --help` executes cleanly and prints placeholder CLI help. ✅
4. `git status` is clean after atomic commit. ⏳ awaiting user confirmation to commit.

