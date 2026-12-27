# Yggdrasil — 迁机与环境依赖指南

本文档说明 Yggdrasil 的依赖分层、在新机器上的 3 步迁移流程，以及 Windows PowerShell 下的常见避坑方法。

## 1. 依赖包功能对照表（核心包 vs 可选组包）

核心默认依赖（`pip install -e .`）**不含** `pyarrow`、`zstandard`、`httpx` 或 `openpyxl`；`ygg-export` 导出的独立交付包也只声明其最小依赖，不强依赖 `pyarrow`。

### 核心包（默认必装）

| 包名（pip 名） | 作用 | 缺失影响 |
| --- | --- | --- |
| `pydantic` | `contracts/` 全部数据模型（`Task`/`Record`/`Artifact`/`Event`/`SiteManifest`）校验 | 无法导入核心，必装 |
| `pyyaml` | 解析 `sites/<site_id>/manifest.yaml` | 无法加载站点清单，必装 |
| `typer` | `ygg` 与 `ygg-export` 命令行框架 | 无法运行 CLI，必装 |

### 可选依赖组（`pyproject.toml` `[project.optional-dependencies]`）

| 可选组 | 包含的包（pip 名 / import 名） | 功能 | 未安装时的降级行为 |
| --- | --- | --- | --- |
| `http` | `httpx`（`httpx`）、`curl-cffi`（`curl_cffi`） | `ctx.http` 常规请求（httpx）与 TLS 指纹伪装 `impersonate="chrome"`（curl_cffi） | 基础存储/差分/策略/GC 仍可用；真实 HTTP 采集需安装 `[http]` |
| `excel` | `openpyxl`（`openpyxl`） | `ExcelSink` 写出 `.xlsx` | CSV/JSONL/Markdown Sink 不受影响；仅在使用 ExcelSink 时提示缺包 |
| `lake` | `pyarrow`（`pyarrow`）、`zstandard`（`zstandard`） | `pyarrow`：冷层 Parquet 湖仓读写与冷湖归档；`zstandard`：原始快照透明 `.zst` 压缩与读取（`ygg run` 默认启用压缩；Python 侧可传 `ArtifactStore(..., compress=True)` 或设 `YGG_ARTIFACT_COMPRESS=1`） | `pyarrow` 不影响快照压缩；缺 `zstandard` 时 `ArtifactStore` **优雅回退原样落盘**（不压缩、不报错），设 `YGG_ARTIFACT_COMPRESS=0` 也可强制关闭压缩；既有 `.zst` 文件需装回 `zstandard` 才能解压读取 |
| `ui` | `fastapi`（`fastapi`）、`uvicorn`（`uvicorn`） | 温润米纸风本地网页控制台 `ygg ui`（存储观测、一键采集/GC/归档、单站隔离体检、榜单只读浏览、异常任务查看） | 仅 `ygg ui` 需要；未安装时执行 `ygg ui` 会友好提示运行 `python -m pip install -e ".[ui]"` 并以退出码 1 退出，其余 CLI 与 `ygg-export` 完全不受影响；冷湖归档另需 `[lake]` |
| `browser` | `playwright`（`playwright`） | 动态页面渲染采集（`browser` 能力） | 仅声明 `browser` 的站点需要；声明 `browser` 的插件懒加载检查 |
| `media` | `yt-dlp`（`yt_dlp`） | 外部音视频下载器场景（配合 `external_bins`） | 普通流式下载（基于 `ctx.http.stream_get`）不依赖 `yt-dlp` |
| `dev` | `pytest`、`ruff` | 离线测试与代码规范检查 | 仅开发/验收机器需要 |
| `all`（汇总组） | 汇总 `http`、`excel`、`lake`、`ui`、`dev` 的全部包 | 本机完整日常开发与采集环境一键安装 | 不含重型 `browser` / `media`（按需另装 `.[browser,media]`） |

> 安装任何可选组都只需在 extras 位置声明，例如：`python -m pip install -e ".[http,lake,dev]"`。

## 2. 新机器 3 步迁移指南

适用场景：把一台已跑过 Yggdrasil 的 Windows 机器完整迁到另一台新机器（代码 + 环境 + 历史数据）。

### Step 1：建环境（Conda `Yggdrasil`，Python 3.11）

在新机器安装 Miniconda/Anaconda 并克隆（或拷贝）代码仓库后，在仓库根目录任选其一：

```powershell
# 方式 A：直接用根目录 environment.yml 创建 Python 3.11 环境并 editable 安装 .[all]
conda env create -f environment.yml
conda activate Yggdrasil

# 方式 B：手动建环境（如果 environment.yml 已建过环境但 pip 依赖未更新，用方式 B 的 Step 2 补齐）
conda create -n Yggdrasil python=3.11 pip -y
conda activate Yggdrasil
```

> 如果新机器提示 `CondaError: Run 'conda init' before 'conda activate'`，先执行一次 `conda init powershell`，**关闭并重新打开 PowerShell** 再继续。

### Step 2：Editable 安装全部日常依赖 + 迁移数据目录

```powershell
conda activate Yggdrasil
python -m pip install -e ".[all]"

# 如果目标环境还需要跑动态浏览器或 yt-dlp，再按需追加：
# python -m pip install -e ".[browser,media]"
```

数据迁移（**先在旧机器停止所有 `ygg run` / `ygg schedule` 进程**，确保 SQLite WAL 已落盘）：

1. 把旧机器的数据目录整体复制到新机器（例如仍放仓库根目录 `.ygg_data/`）：
   - 包含 `tasks.db`、`records.db`、`events.db`（若存在 `-wal` / `-shm` 文件且旧进程已停，一般已合并或随停进程清理，整目录拷贝最稳妥）、`artifacts/`、以及可能存在的 `lake/`、`media/`。
2. 把旧机器的 `.env` 文件复制到新机器仓库根目录（`.env` 被 `.gitignore` 忽略，不会随 `git clone` 迁移；如果 `YGG_DATA_DIR` 指向仓库外绝对路径，记得改成新机器上的路径或迁过去对应目录）。
3. 若旧机器数据库很大，只需保留结构化记录与锚点也可只拷 `records.db` 与 `.env`，`tasks.db`/`events.db` 会由 CLI/Worker 自动补齐缺失表（`entity_latest` 也会在首次打开 `records.db` 时自动从 `records` 回填）。

### Step 3：验收（确认环境、插件、历史数据与存储观测可用）

```powershell
conda activate Yggdrasil
ygg status
ygg storage stats
ygg site list
```

验收标准：
- `ygg status` 正常打印各状态任务数、记录总数与最近事件，不抛 `ModuleNotFoundError`。
- `ygg storage stats` 正常打印 `db/`、`lake/`、`artifacts/`、`media/` 四层文件数、字节数、SQLite 表行数与站点/schema 分布（首次打开含历史 `records.db` 的库时，`entity_latest` 已自动回填）。
- 需要全量离线回归时再执行：`python -m pip install -e ".[all]"` 后运行 `ruff check src sites tests` 与 `pytest -q`。

## 3. Windows PowerShell 常见避坑提示

1. **永远用 `python -m pip`，不要直接敲 `pip`**：
   PowerShell 里 `pip` 可能解析到 Conda `base` 环境或系统 Python 的 `pip.exe`，导致包装到了别的环境而 `ygg` 找不到。
   - 检查当前解释器：`python -c "import sys; print(sys.executable)"`，应指向 `...\conda\envs\Yggdrasil\python.exe`。
   - 安装/卸载统一写法：`python -m pip install -e ".[all]"`、`python -m pip list`。
   - `python -m pytest -q` 同理，避免跑到别的 Python 的 pytest。

2. **代理环境变量写法（PowerShell 与 bash 完全不同）**：
   - 当前 PowerShell 会话临时设置（仅本窗口有效）：
     ```powershell
     $env:YGG_HTTP_PROXY = "http://127.0.0.1:7897"
     $env:YGG_HTTPS_PROXY = "http://127.0.0.1:7897"
     # 如希望 httpx 等第三方库也走同一代理（注意 manifest 中 proxy_mode: direct 的站点会主动忽略）：
     $env:HTTP_PROXY = $env:YGG_HTTP_PROXY
     $env:HTTPS_PROXY = $env:YGG_HTTPS_PROXY
     ```
   - 清除当前会话代理（排查国内站直连问题时）：
     ```powershell
     Remove-Item Env:YGG_HTTP_PROXY -ErrorAction SilentlyContinue
     Remove-Item Env:YGG_HTTPS_PROXY -ErrorAction SilentlyContinue
     Remove-Item Env:HTTP_PROXY -ErrorAction SilentlyContinue
     Remove-Item Env:HTTPS_PROXY -ErrorAction SilentlyContinue
     # 或赋值空字符串：$env:YGG_HTTP_PROXY = ""
     ```
   - **不要写 `export YGG_HTTP_PROXY=...`**（bash 语法，PowerShell 会报错）。
   - `setx YGG_HTTP_PROXY "http://127.0.0.1:7897"` 写入的是**永久用户环境变量**，且**对当前已打开的 PowerShell 窗口不生效**，需重开终端；排查问题时优先用 `$env:` 临时设置。

3. **extras 方括号必须加引号**：
   PowerShell 会把未加引号的方括号当通配符解析。务必写 `python -m pip install -e ".[all]"` 或 `python -m pip install -e ".[http,lake]"`，不要裸写 `.[all]`。

4. **脚本执行策略（激活虚拟环境或自定义 `.ps1` 报错时）**：
   Conda 环境激活通常由 `conda activate Yggdrasil` 完成；若手动 `. .\venv\Scripts\Activate.ps1` 提示禁止运行脚本：
   ```powershell
   Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
   ```

5. **数据目录路径与 WAL 拷贝**：
   - 路径建议写 `.ygg_data`（相对仓库）或显式 Windows 路径 `$env:YGG_DATA_DIR = "D:\ygg_data"`，避免写 Git Bash 的 `/e/...` 路径给原生 Python。
   - 迁移 `.ygg_data/` 前先停 Worker；不要在两个机器上同时把 `.ygg_data` 放在同一个网盘同步目录里并发写 SQLite。

## 4. Windows 无人值守定时采集

仓库自带 PowerShell 脚本（无需预先激活 Conda，脚本自动定位 `Yggdrasil` 环境的 `python.exe`）：

- `scripts/run_daily_collect.ps1`：读取仓库根目录 `.env`（未配置 `YGG_HTTP_PROXY` 时默认代理 `http://127.0.0.1:7897`），依次静默执行 `schedule run --once` 与 `run --worker watch -c 4`，日志追加到 `<数据目录>/logs/daily.log`（默认 `.ygg_data/logs/daily.log`）；加 `-Maintenance` 顺带执行 `storage archive` 与 `storage gc`。
- `scripts/install_scheduled_task.ps1`：在当前用户任务计划程序注册每日任务，默认每天 `12:00` 执行 `run_daily_collect.ps1`：

```powershell
# 一键注册（默认每天 12:00；可用 -Time 自定义，加 -Maintenance 让定时任务顺带归档与 GC）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_scheduled_task.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_scheduled_task.ps1 -Time "08:30" -Maintenance

# 卸载定时任务
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_scheduled_task.ps1 -Uninstall
```

迁机后如需定时采集，在新机器仓库根目录重新运行一次 `install_scheduled_task.ps1` 即可（脚本使用当前用户交互式令牌运行，无需保存密码，且能访问当前会话的 `127.0.0.1` 本地代理）。

## 5. 本地网页控制台与桌面一键启动（`[ui]`）

安装（已装 `.[all]` 则默认包含）：

```powershell
python -m pip install -e ".[ui]"
```

三种启动方式（默认地址均为 `http://127.0.0.1:8765`）：

1. **CLI 直接启动**：`ygg ui`（或 `python -m yggdrasil ui`），启动约 1 秒后自动用默认浏览器打开页面；可选 `--host`（默认 `127.0.0.1`）、`--port`、`--no-browser`。
2. **PowerShell 脚本启动**：`powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\launch_ui.ps1`（支持 `-Port 8765`、`-NoBrowser`）。脚本自动定位 Conda `Yggdrasil` 环境 `python.exe`（含无预激活终端下的注册表 PATH 回退），读取 `.env` 并在未配置代理时默认使用 `http://127.0.0.1:7897`，切换工作目录到仓库根目录后前台运行。
3. **桌面快捷方式双击启动**（指向 `launch_ui.ps1` 并带 `-NoExit` 保留窗口，方便看日志与停止服务）：

```powershell
# 创建桌面快捷方式「Yggdrasil 控制台.lnk」（先加 -WhatIf 可预演不落盘）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create_desktop_shortcut.ps1

# 移除桌面快捷方式（同样支持 -WhatIf）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create_desktop_shortcut.ps1 -Remove
```

注意事项：
- 快捷方式内记录的是脚本的**绝对路径**；仓库目录迁移后请在新位置重新运行一次 `create_desktop_shortcut.ps1` 覆盖更新。
- 控制台默认只绑定本地回环地址 `127.0.0.1`，请勿改为 `0.0.0.0` 暴露到局域网（页面无鉴权，仅供本机使用）。
- 「一键全站采集」有非阻塞互斥锁防并发重入；单站「体检」走临时隔离库不污染正式任务台账；热库与任务列表只读查询使用 `PRAGMA query_only = ON`；「冷湖归档」需同时安装 `[lake]`（缺 `pyarrow` 时按钮结果条会直接给出 `.[lake]` 安装提示）。
