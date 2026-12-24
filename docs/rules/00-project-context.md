# 00 — 项目背景、目标与运行环境

## 1. 项目背景

- 项目名称：`Yggdrasil`（占位，待补充）
- 一句话定位：`[填入：一句话说明项目做什么、给谁用]`
- 立项动机：`[填入：为什么做这个项目，解决什么问题]`

## 2. 项目目标

- 核心目标：`[填入：可衡量的核心目标]`
- 非目标（明确不做的事）：`[填入：本期不做的范围，避免范围蔓延]`

## 3. 运行环境# 00 — Project Context & Environment

## Vision
Yggdrasil is a local-first, modular personal web data acquisition infrastructure designed for two simultaneous goals:
1. Unified personal operation: one monorepo, shared capabilities, zero duplicated boilerplate across sites.
2. Clean commercial extraction: any site plugin can be exported by `exporter` into a minimal, standalone, client-ready Python package.

## Runtime Environment
- OS: Windows (paths MUST use `pathlib.Path`; never hardcode `/` or `\` separators or drive letters).
- Python: 3.11 inside Conda environment `Yggdrasil`.
- Package root: `src/yggdrasil/` (src-layout), CLI command: `ygg` (and `python -m yggdrasil`).
- Packaging: Single root `pyproject.toml` using PEP 621 optional dependency groups (`http`, `browser`, `media`, `excel`, `dev`).

## Core Philosophy
- Core layers (`contracts`, `capabilities`, `storage`, `runtime`) are domain-agnostic.
- All website-specific logic lives exclusively inside `sites/<site_id>/`.
- Runtime data (SQLite DBs, downloaded artifacts, logs, cookies) MUST stay outside source packages and NEVER enter exported deliverables.

| 项 | 值 | 说明 |
| --- | --- | --- |
| 语言/运行时 | Python 3.12.x（venv 隔离） | 隔离环境位于 `.venv/` |
| 操作系统 | Windows（开发）/ `[填入：目标部署环境]` | |
| 包管理 | pip（`requirements.txt` 占位） | `[填入：锁文件策略]` |
| 关键依赖 | `[填入：核心依赖与版本]` | |

## 4. 环境初始化（已就绪）

```powershell
python -m venv .venv
# 激活（Windows PowerShell）
. .\.venv\Scripts\Activate.ps1
# 验证
python --version
```

> 环境缓存与临时产物已由 `.gitignore` 忽略，禁止提交 `.venv/`。
