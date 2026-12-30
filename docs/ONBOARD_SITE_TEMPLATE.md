# 新站接入标准提示词模板（Coding Agent 填空即用）

> 用途：把下面「填空区 + 固定执行流」整段复制给 Coding Agent，即可按 Yggdrasil 既有规矩接入一个新站点。
> 参照标杆：榜单站（`ranking.item`）见 `sites/hackernews_ranks/`、`sites/bilibili/`；长文站（`article.item`）见 `sites/learning_scientists/`、`sites/barbell_medicine/`、`sites/psyche/`、`sites/core_econ/`。
> 契约细节以 `docs/PLUGIN_API.md`、`docs/rules/`、`AGENTS.md` 为准。

## 一、顶部填空区（发单前先填完，不要留空）

```text
【目标站点 URL】      https://example.com/            # 入口首页 / 列表页 / 目录页均可
【站点 ID】           example_site                    # 小写下划线，须与 sites/<site_id>/manifest.yaml 一致
【数据模式】          ranking.item 或 article.item     # 榜单/排行用 ranking.item；长文正文用 article.item
【领域标签】          tech / finance_econ / psychology # article.item 的 domain_tag；榜单按既有语义填写
【代理模式】          direct 或 inherit                # 国内直连用 direct；海外站走 YGG_* 代理用 inherit
【是否挂定时】        是 / 否                          # 长文语料库（article.item）必须为「否」，schedules: []
【探路代理（可选）】  http://127.0.0.1:7897            # 本机实弹探路用；inherit 站点探测时经此代理
【目标语言/地区】     en / zh-CN / ja                # article.item 的 lang
【允许修改范围】      sites/<site_id>/**、必要的 markdown.py 最小修复、docs/ARCHITECTURE_MAP.md、HANDOFF.md
```

硬红线（写进任务开场白，逐条执行）：

- 零改动既有其他站点插件；不触碰 `.ygg_data/`（长文另用 `.ygg_corpus/`）；不执行 `git commit`，等用户本机验收后授权。
- 不污染 `ygg-export` 轻量化边界与核心默认依赖；站点生产代码只用 stdlib 纯内存子集 + `yggdrasil.contracts` + 本站兄弟模块，不禁用 `ctx` 注入的 IO。
- 不改核心层业务；`capabilities/markdown.py` 只有在实弹 HTML 暴露真实提取缺陷时才做最小向后兼容修复，否则零改动。

## 二、固定执行流（按顺序，每步留证据）

### 1) 实弹探路 → 落真实裁剪 fixture（禁止盲猜 DOM）

- 先查 `robots.txt` / Sitemap / RSS / 列表归档页 / 页面内嵌 JSON（如 `__NEXT_DATA__`、JSON-LD、WP REST、`toc.json`），确认真实列表发现方式与排序稳定性；过滤非目标类型（纯视频、tag/分类页、根页、重复 URL）。
- 再看正文页真实 DOM：确认正文容器选择器（必要时 `exclude_selector` 剔除正文内营销卡/分享条/订阅框）、标题/作者/发布时间/分类（`section_path`）来源；涉及公式/表格/定义框时，明确 DOM 形态并实测 `html_to_markdown` 输出。
- 把**脱敏/裁剪后的真实样本**存到 `sites/<site_id>/tests/fixtures/`（列表/目录页 + 代表性正文页，保留必要噪声节点用于验证过滤）；裁剪脚本等中间产物不要留在仓库。
- 长文站（`article.item`）检查项：`section_path` 层级来源（分类面包屑 / 教材 TOC 书名+单元）、正文词数下限（过滤极短页）、纯视频/空壳页跳过事件。
- 榜单站（`ranking.item`）检查项：榜单容量、排名字段、分页/游标、字段缺失处理、限速与定时周期（按站点允许程度设置 `schedules`）。

### 2) 契约字段对齐（`manifest.yaml` + `connector.py` + 子模块）

- `manifest.yaml` 必须如实声明：`site_id`、`mode: full`（或 `lite`）、`proxy_mode`（按填空区）、`workers`（榜单通常 `watch`，长文 `graph`）、`capabilities`（如 `[http, rate_limit, retry]`）、`external_bins`、`rate_limit.requests_per_minute`/`max_concurrency`（保守）、`default_sinks`、`export.entry_worker`/`entry_action`、`extra_assets`、`schedules`。
- `schedules`：榜单站按需挂载并写清 action/interval；**长文站必须 `schedules: []`**，严禁混入日常榜单定时调度。
- 目录结构：`sites/<site_id>/manifest.yaml`、`__init__.py`、`connector.py`（只做 action 轻路由）、`crawl.py`/`rank.py` 等业务子文件、`_common.py`（应包含 manifest 同款 `site_id` 与 `domain_tag`，并注入到 data）、`tests/`。
- `article.item` 数据字典字段：`title` / `url`（规范化、去 tracking 参数与 fragment）/ `content_markdown` / `domain_tag` / `author` / `published_at`（统一 `YYYY-MM-DD`，缺失为 `None`）/ `section_path`（list[str]）/ `lang` / `word_count`（`count_words` 结果）/ `extra`（`site` 必填）。`Record` 必须带 `schema_id="article.item"`、`schema_version="1.0"`、`entity_key="<site_id>:article:<规范化URL>"`、确定性 `record_id`（`uuid5`）与 `content_hash`。
- `ranking.item` 按 `docs/PLUGIN_API.md` 契约对齐字段与 `entity_key`，不要臆造新 schema。

### 3) 长文 `crawl` 的 `limit` 配额与增量跳过（硬语义）

- `crawl` 为入口 action（与 `scripts/run_corpus.ps1` 的 `--payload-json '{"limit": N}'` 对齐），默认 `limit = 5`，`offset` 为游标。
- `limit` 只统计「本次新派生的未入库文章」：先读 runtime 注入的 `task.params["existing_entity_keys"]`，命中 `entity_key` 的文章直接跳过；当前页 `articles[offset:offset+limit]` 凑够 `limit` 篇新文章立即停止，**严禁派生多余下一页 `crawl`**。
- 仅当本页因跳过旧文章或列表不足导致 `newly_enqueued < limit`，且后面仍有条目时，才派生一个 continuation `crawl`：`params={"offset": offset+len(page), "limit": limit - newly_enqueued}`，`idempotency_key` 包含 `offset`/`limit`/父 `task_id` 防误去重；剩余配额 `<= 0` 立即终止。
- `fetch_article`：显式检查正文/有效容器，内容为空或词数低于阈值时返回 0 记录 + `EventSpec` 说明，不静默入库；稳定异常向上抛给 Worker 重试分类。

### 4) 离线单测（严禁真实网络）

- 使用 `yggdrasil.testing.FakeHTTPTransport` + `make_test_context` + 临时 SQLite `tmp_path`，所有请求只走 fixture，`pytest` 内零真实网络。
- 必测用例：
  - manifest 契约（`site_id`、mode、proxy_mode、限速、入口 action，长文站断言 `schedules == []`）；
  - 列表/目录发现（过滤噪声/非目标类型、去重、顺序稳定、真实 fixture 路径）；
  - 正文提取（标题/作者/日期/`section_path`/`word_count == count_words`、公式/表格/定义框或榜单字段、噪声剔除）；
  - `limit` 精确截断（默认 5、本页凑满不派生下一页、跳过旧文章带扣减配额翻页、整页旧/尾部/重复幂等 key）；
  - 二次运行断点续传（`GraphWorker` 临时库：首轮入库、次轮跳过已锚定且正文页 HTTP 调用次数不增、全部锚定后零正文请求）；
  - 短页/缺容器跳过事件。

### 5) 文档同步与门禁（全绿才能收尾）

- 新增/修改 manifest、CLI 或核心决策后：运行 `ygg docs sync`，再运行 `ygg docs sync --check` 必须通过；`docs/SITES_CATALOG.md` 只由同步命令自动更新。
- 增量更新 `docs/ARCHITECTURE_MAP.md`（保持 ≤150 行）与 `HANDOFF.md`（记录探路结论、fixture、契约实现、测试与验证数字）；若本次沉淀了新模板/新规矩，同步更新本文件或 `docs/PLUGIN_API.md`。
- 门禁命令（Windows Conda `Yggdrasil` 环境）：
  - `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe -m ruff check src sites tests`
  - `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe -m pytest -q`（将 `TEMP`/`TMP` 指到工作区临时目录并配 `--basetemp`，避免系统 Temp ACL 问题；须含 AST 架构审计与 `ygg-export` 黑盒冒烟全绿）
  - `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe -m yggdrasil docs sync` / `docs sync --check`（或 `ygg docs sync`）

### 6) 本机实弹验收命令（交付给用户，不自动执行或提交 Git）

- 长文站：
  - `.\scripts\run_corpus.ps1 -Site <site_id> -Limit 5`（默认 `YGG_DATA_DIR=.ygg_corpus`、代理 `http://127.0.0.1:7897`）
  - 再跑一次同命令：确认只抓后续新文章、已入库文章不重复请求正文页；用 `-Stats` 或 `ygg storage stats --data-dir .ygg_corpus` 检查记录。
- 榜单站（按实际 work/action）：
  - `python -m yggdrasil --data-dir .ygg_data enqueue --site <site_id> --action <action>`
  - `python -m yggdrasil --data-dir .ygg_data run --worker <watch|graph|media> --site <site_id> --max-tasks 100`
  - 用 `ygg storage stats` 或 `ygg ui` 核对记录与任务状态；若挂定时，再用 `ygg schedule list` / `ygg schedule run --once` 核对幂等派单。
- 验收满意后由用户明确授权再执行 Git 提交。

## 三、最短可直接复制的发单骨架

```text
请为 Yggdrasil 接入新站，严格按 docs/ONBOARD_SITE_TEMPLATE.md 执行：
【目标站点 URL】<url>
【站点 ID】<site_id>
【数据模式】<ranking.item|article.item>
【领域标签】<domain_tag>
【代理模式】<direct|inherit>
【是否挂定时】<是|否>（article.item 必须为否，schedules: []）
【探路代理】http://127.0.0.1:7897
先实弹探路并把裁剪后的真实样本落到 sites/<site_id>/tests/fixtures/，再实现插件与离线测试；
遵守 limit 精确截断与 existing_entity_keys 增量跳过；最后跑 ygg docs sync、docs sync --check、ruff check src sites tests、全量 pytest -q，增量更新 ARCHITECTURE_MAP.md 与 HANDOFF.md，停下等我本机实弹验收，暂不提交 Git。
```
