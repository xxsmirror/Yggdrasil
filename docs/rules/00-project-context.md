# 00 — 项目背景、目标与运行环境

## 1. 项目背景与定位

- 项目名称：`Yggdrasil`（本地优先的个人网页数据采集基础设施）。
- 一句话定位：面向个人长期运营的多站点网页数据采集、快照差分、冷热分层存储与本地控制台，同时支持把单个站点插件导出为最小独立交付包。
- 两个并行目标：
  1. **统一个人运营**：单仓库、共享能力层（`capabilities`/`storage`/`runtime`），站点插件零重复样板代码。
  2. **干净的商业抽取**：任一站点插件可通过 `exporter`（`ygg-export`）拆成最小、独立、可直接交付给客户的 Python 包。
- 立项动机：把分散的爬虫脚本收敛为可审计、可断点续传、可离线验证、可分层交付的工程化底座，避免每接一个站点就复制一套 HTTP/限速/重试/存储逻辑。

## 2. 项目目标与边界

- 核心目标：
  - 协议与状态机单一事实源（`docs/spec.md`），核心层与站点业务彻底隔离；
  - 任务台账 at-least-once（SQLite WAL + 租约 fencing + 指数退避 + 死信）；
  - 快照/差分/实体锚点/冷湖（Parquet + manifest 水位线）与只读消费契约；
  - 站点插件离线单测零真实网络，AST 架构审计与 `ygg-export` 黑盒冒烟常绿。
- 非目标：
  - 不做通用分布式爬虫集群，不做反爬对抗军备竞赛；
  - 核心层不出现特定网站业务模型，站点逻辑只允许存在于 `sites/<site_id>/`；
  - 不把运行时数据（`.ygg_data/`、`.ygg_corpus/`、cookies、日志）打进导出包或提交进 Git。

## 3. 运行环境（实际配置）

| 项 | 值 | 说明 |
| --- | --- | --- |
| 语言/运行时 | Python 3.11 | 类型注解使用 `from __future__ import annotations` |
| 虚拟环境 | Conda 环境 `Yggdrasil` | 测试/CLI 请用 `E:\PythonEnvironment\conda\envs\Yggdrasil\python.exe -m ...`（本机默认 `python` 为未装依赖的 Conda base） |
| 操作系统 / Shell | Windows + PowerShell 5 | 路径必须用 `pathlib.Path`；`.bat` 脚本保持纯 ASCII + 第 2 行 `chcp 65001 >nul` |
| 包根 / CLI | `src/yggdrasil/`（src-layout），入口 `ygg` / `python -m yggdrasil` | 打包为根 `pyproject.toml`（PEP 621） |
| 核心依赖 | `pydantic`、`pyyaml`、`typer` | 可选依赖组：`http`、`browser`、`media`、`excel`、`lake`、`ui`、`dev`、`all` |
| 数据目录 | 单库 `.ygg_data/`（或 `YGG_DATA_DIR`）+ 逻辑分池（`pool`/`archetype` 列） | `tasks.db`/`records.db`/`events.db`/`artifacts/`/`lake/`/`logs/`；长文语料可用 `scripts/run_corpus.ps1` 指向物理隔离的 `.ygg_corpus/` |
| 本机测试避坑 | 系统 Temp 目录存在 ACL 异常 | 跑 `pytest` 时将 `TEMP`/`TMP` 指到工作区临时目录并配 `--basetemp`（如 `.tmp_pytest`）；测试必须完全离线 |

## 4. 核心原则

- 核心层（`contracts`、`capabilities`、`storage`、`runtime`）保持领域无关。
- 所有网站专属逻辑只存在于 `sites/<site_id>/`。
- 运行时数据（SQLite DB、下载产物、日志、cookies）必须留在源码包之外，绝不进入导出交付物。
- 轻量化导出边界：`ygg-export` 只按显式白名单拷贝最小文件集，`pyarrow`/`openpyxl`/`fastapi` 等重依赖仅限专属模块函数内懒加载。

## 5. 环境初始化与验证

```powershell
# 激活 Conda 环境（或直接调用环境内 python.exe）
conda activate Yggdrasil
python --version

# 质量门禁
ruff check src sites tests
python -m yggdrasil docs sync --check
$env:TEMP = "E:\Space\Yggdrasil\.tmp_pytest"
$env:TMP = "E:\Space\Yggdrasil\.tmp_pytest"
python -m pytest -q --basetemp .tmp_pytest
```

> 运行时数据与临时产物已由 `.gitignore` 忽略，禁止提交 `.ygg_data/`、`.ygg_corpus/`、`.tmp_pytest/` 与 `.env`。
