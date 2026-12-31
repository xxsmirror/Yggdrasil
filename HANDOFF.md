# Yggdrasil — Session Handoff

## Current Status
- Active Stage: **Slice 12C 运行时调度、HTTP/熔断能力层核心加固与文档瘦身** — **DONE（离线验证全绿：451 passed, 1 warning；ruff / docs sync --check 全绿；等待用户验收，未执行 Git 提交）**。
- Baseline: Slice 12B 基线 424 passed → 当前 451 passed（净增 27 项）；历史切片完整记录已无损归档至 `docs/archive/HANDOFF_HISTORY.md`。
- Working tree: 未提交工作树含 Slice 11B 实弹验收修复 + 11C + 12A + 12B + 12C。

## Slice 12C Completion Record（全量审计清零 1/4：H1/H3/M1/M2/M3/M6/M7/M8/M11/L2/L3/L4/L11）
- **1. [H1] 长任务租约心跳 + 安全失败**
  - `runtime/workers/_dispatch.py` 新增共享 `LeaseHeartbeat`（守护线程 + 独立 SQLite 连接周期续租，默认间隔 `max(1s, lease_ttl/3)`，支持注入 clock/interval），`WatchWorker`/`GraphWorker` 构造参数新增 `lease_renew_seconds` 并在 `run_once` 包裹处理全程；`mark_succeeded` 前停止心跳。
  - `mark_failed_safe` 显式捕获 `LeaseOwnershipError` 降级为 warning 日志（不二次抛错击穿 `runner.py` 并发池）；watch/graph `run_once` 捕获 `LeaseOwnershipError` 安全终止，不触碰已被接管任务状态。
- **2. [M7] 异常分类收窄**
  - `classify_error` 将 `TypeError/KeyError/AttributeError/ValueError/NameError/ImportError/IndexError/SyntaxError/ZeroDivisionError` 与 `CapabilityNotDeclaredError`/`ContractViolationError`/`LeaseOwnershipError` 归为不可重试；`CircuitOpenError` 显式归为受控退避（retryable）避免熔断期无意义连撞。
- **3. [M8] 统一脱敏与截断**
  - 在 `storage/record_store.py`（实际 `EventStore` 所在文件，仓库无 `event_store.py`）新增纯 stdlib 脱敏入口：`redact_sensitive_text`（Authorization/Proxy-Authorization/Cookie/Set-Cookie/X-Api-Key 等敏感头、URL `token/key/secret/password/passwd/auth/sig/signature/access_token/refresh_token/api_key/session` 查询参数、JSON 敏感键）、`sanitize_event_metadata`（递归敏感键掩码 + 字符串截断 500）、`sanitize_error_message`（脱敏 + 上限 1000）。`EventStore.append` 落盘前统一清洗 `message`/`metadata`；`_dispatch.mark_failed_safe` 的 `last_error` 走统一入口。
- **4. [H3+M1+M2+M3] HTTP 客户端与熔断器四连修**
  - **H3**：`_merge_auth` 统一合并凭据 Cookie 与显式 `cookies`，`request()` 与 `stream_get()` 的 curl_cffi `impersonate` 分支均透传合并后的 cookie dict。
  - **M1**：`CircuitBreaker.record_result` 将 `status=None`/`failure=True` 计为失败；`stream_get` 建连/流初始化异常记录失败并释放并发槽与 HALF_OPEN 探针标记；HALF_OPEN 探针失败重新回到 OPEN 而非误重置 CLOSED。
  - **M2**：`StreamedResponse` 持有并发槽至 `close()`/`__exit__`/迭代耗尽并幂等释放（`iter_chunks` 包装 finally + 线程锁）；`RetryPolicy.execute` 新增 `before_attempt`/`after_attempt` 钩子，`request()` 每次尝试前经熔断门禁 + 取速率令牌与并发槽，单次尝试结束立即释放槽再退避睡眠（每次重试均消耗 rpm 令牌）。
  - **M3**：`http.py` 对 401/403 记录熔断结果后抛 `NonRetryableError`（不再返回成功数据）；`stream_get` 对 401/403 关闭流、释放槽后抛 `NonRetryableError`；watch/graph lite 分支显式校验 `resp.ok`，禁止把 401/403 拦截页保存为快照并标 `succeeded`。
- **5. [M6] GraphWorker 持久化插件 artifacts**
  - `GraphWorker` 对齐 WatchWorker：注入 `ctx.artifact_writer` 回调、合并 `writer_saved + result.artifacts` 调用 `persist_plugin_artifacts` 落盘并写 `artifact_saved` 事件、记录 `last_artifacts`，插件返回事件与产物不再静默丢弃。
- **6. [M11+L3+L4] 调度器与派生加固**
  - `scheduler.py` 幂等键升级为 `sched:{site_id}:{action}:{worker}:{interval_seconds}:{params_sha256[:12]}:{bucket}`（规范化 JSON 排序序列化），同 action 不同 params/worker/interval 不再撞键。
  - `discover_schedules` 捕获 manifest 异常时输出含站点名、异常类型/消息的结构化 warning（`extra={"site_id", "error_type", "error"}` + `exc_info`），不再静默吞错。
  - `_dispatch._enqueue_spec` 校验 `TaskSpec.site_id == parent_task.site_id`（跨站抛 `ContractViolationError`）；`persist_plugin_result` 增加单次执行 `next_tasks` 上限 `MAX_NEXT_TASKS_PER_EXECUTION = 1000`。
- **7. [L2] markdown 防递归爆栈**
  - `capabilities/markdown.py` 的 `_raw_text`/`_find_first`/`_mark_excluded`/`_find_tex_annotation`/表格收集改为迭代遍历；渲染函数通过 `_RenderContext.depth` + `MAX_RENDER_DEPTH = 80` 显式限深并回退纯文本提取；2000 层嵌套 `<div>`/`<span>` 不再触发 `RecursionError`。
- **8. [L11] 文档修复与瘦身**
  - `docs/rules/00-project-context.md` 修复损坏标题行，补全实际环境（Python 3.11 / Conda `Yggdrasil` / Windows PowerShell 5 / 单库 `.ygg_data` + 逻辑分池 / 临时目录避坑）。
  - `HANDOFF.md` 历史记录无损归档至 `docs/archive/HANDOFF_HISTORY.md`；本文件精简至 150 行内；`docs/ARCHITECTURE_MAP.md` 与 `docs/PLUGIN_API.md` 同步幂等键格式与 12C 架构决策。
- **9. 测试与门禁**
  - 更新既有测试意图：`tests/capabilities/test_http.py` 403 断言改为 `NonRetryableError`；`tests/runtime/test_dispatch.py` `classify_error` 新分类；`tests/runtime/test_concurrency.py` 共享熔断 403 改为失败统计；`tests/integration/test_fault_injection.py` drill5 403 断言更新。
  - 新增离线测试：`tests/capabilities/test_http.py`（H3 cookie 合并、M1 HALF_OPEN 探针释放、M2 流持有/幂等释放并发槽、M2 重试退避前释放槽与逐次取令牌、M3 401/stream 403）；`tests/capabilities/test_retry.py`（status=None 计失败、HALF_OPEN 失败清探针、逐次尝试钩子顺序）；`tests/capabilities/test_markdown.py`（2000 层 div/span 不爆栈）；`tests/runtime/test_dispatch.py`（租约丢失不抛错、last_error/Event 脱敏截断、跨站拒绝、next_tasks 上限、LeaseHeartbeat 续租与失权）；`tests/runtime/test_scheduler.py`（同 action 不同 params/worker/interval 不撞键、discover_schedules 结构化 warning）；`tests/runtime/test_worker_hardening.py`（lite 403 不成功、长任务心跳续租、watch/graph 失权安全终止、并发池不炸、GraphWorker 落盘 artifacts/events）。
  - 验证：`ruff check src sites tests` → **All checks passed!**；`python -m yggdrasil docs sync --check` → 两份 `[ok]`；全量 `pytest -q`（Conda `Yggdrasil`、工作区 `.tmp_pytest` TEMP/`--basetemp`）→ **451 passed, 1 warning in 145.59s**（唯一 warning 仍为 Starlette TestClient httpx 上游弃用提示；含 AST 架构审计与 `ygg-export` 黑盒冒烟）。
  - 红线遵守：未改动 media worker、storage 底层归档/GC、ui、exporter；`record_store.py` 仅新增 M8 脱敏入口并在 `EventStore.append` 调用（无新模块，`ygg-export` 白名单与轻量边界不受影响）；未执行 `git commit`。

## Recent Slices (Summary)
- **Slice 12B（424 passed）**：单库分池控制台改造——`ui/service.py` 站点清单返回 `pool`/`archetype` 并默认隐藏 `test_targets`；顶部业务池胶囊 + 站点运行/体检/复制命令三件套；`/api/tasks/queue` 只读排队分布与 `/api/tasks/purge`（dry-run 默认）清理；入库抽检台默认 15 条、snapshot 按最新批次 + 排名升序、document 正文抽屉与 asset 字段展示。
- **Slice 12A（420 passed）**：关闭 7 个榜单站隐式 `fetch_entity` 派生（`fetch_details` 默认 False）；新增 `ygg tasks purge` 默认 dry-run 队列清理 CLI；引入 5 原形 `snapshot/document/event/entity/asset` 与单库逻辑分池 `pool`（旧库幂等补列回填）；`Record`/`SiteManifest`/`RecordStore` 同步支持并按 manifest 落值。
- 更早历史（11A/11B/11C、Patch v1.3.1 及之前）详见 `docs/archive/HANDOFF_HISTORY.md`。

## Next Plan
1. **Slice 12D**：media worker 加固（审计项清零 2/4）。
2. **Slice 12E**：storage 底层归档/GC 加固（审计项清零 3/4）。
3. **Slice 12F**：ui 与 exporter 加固（审计项清零 4/4）。
4. 用户本机验收 Slice 12C 后授权 Git 提交；`.ygg_corpus/` 补入 `.gitignore` 待用户确认。

## Quick Handoff Tips
- 本机默认 `python` 为 Conda base（未装依赖）；测试/CLI 请用 `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe -m ...`（或 `conda activate Yggdrasil`）。
- 系统 Temp 目录存在 ACL 异常：跑 `pytest` 将 `TEMP`/`TMP` 指到工作区临时目录并配 `--basetemp`（如 `.tmp_pytest`）。
- `.bat` 文件保持纯 ASCII + 第 2 行 `chcp 65001 >nul`；中文提示由 UTF-8 BOM 的 `scripts/ui_background.ps1` 输出。
- `docs/` 下 `CLI_REFERENCE.md`/`SITES_CATALOG.md` 由 `ygg docs sync` 自动生成，勿手改；改动 CLI/manifest 后必须运行 `ygg docs sync` 并确认 `--check` 通过。
