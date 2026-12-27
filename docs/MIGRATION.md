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

## 5. 本地网页控制台：双击即用、自动定时采集与桌面启动（`[ui]`）

安装（已装 `.[all]` 则默认包含）：

```powershell
python -m pip install -e ".[ui]"
```

### 推荐：Windows 零命令行双击方式

直接双击 `scripts/` 下三个 `.bat`（内部调用同目录 `ui_background.ps1`，均自动定位 Conda `Yggdrasil` 环境的 `pythonw.exe`，无需预激活 Conda）：

1. **`start_ygg.bat`（启动并打开网页）**：先探测 `http://127.0.0.1:8765/api/health`，已在运行就直接打开浏览器；否则用 `pythonw.exe -m yggdrasil ui --no-browser` 无黑框启动，stdout/stderr 重定向到 `.ygg_data/logs/ui.log`，健康检查就绪后自动开浏览器。
2. **`stop_ygg.bat`（一键停止后台）**：优先 `POST http://127.0.0.1:8765/api/system/shutdown` 优雅关停（触发 FastAPI lifespan 关闭守护线程、uvicorn `should_exit` 正常退出并删除 `ui.pid`）；若无响应或超时，读取 `.ygg_data/ui.pid` 并校验目标确为命令行含 `yggdrasil` 的 python/pythonw 进程后再强制结束，避免误杀其他程序。
3. **`toggle_autostart.bat`（开关开机自启）**：在当前用户启动文件夹 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup` 创建或移除 `Yggdrasil 后台自启.lnk`（Target 为 `pythonw.exe`、参数 `-m yggdrasil ui --no-browser`、工作目录为仓库根目录），打印「当前开机自启状态：已开启 / 已关闭」。也可在启动文件夹手动拖放该快捷方式。

### 网页内嵌自动定时采集与配置

- 顶栏「自动定时采集：已开启 / 已关闭」开关与「每日自动维护」默认开启，检查间隔默认 30 分钟；守护线程在启动约 60 秒后做首次检查，之后按间隔执行 `run_collect_once`（复用底座 UTC 时间桶幂等键去重，关机错点后开机自动补抓当前周期），维护每天最多执行一次 `archive + gc`。
- 配置与最近运行状态持久化在 `<数据目录>/ui_settings.json`（原子写入），对应接口 `GET /api/settings`、`POST /api/settings`；健康接口 `GET /api/health` 返回 `{"status": "ok", "pid": ...}`。
- `ygg ui` CLI 启动时会预检目标地址 `/api/health` 防重复实例，并写入/清理 `<数据目录>/ui.pid`，同时加载仓库根目录 `.env` 中的默认值（不覆盖已存在的环境变量，因此开机自启 `pythonw` 也能拿到 `.env` 里的代理配置）。

### 保留的 CLI 与前台窗口方式（全部可用）

- **CLI**：`ygg ui`（或 `python -m yggdrasil ui`），支持 `--host`（默认 `127.0.0.1`）、`--port`、`--no-browser`；全部历史 CLI 命令保持不变，供未来上云复用。
- **前台窗口脚本**：`launch_ui.ps1`（支持 `-Port`、`-NoBrowser`，`python.exe` 前台运行便于看日志）与 `create_desktop_shortcut.ps1`（创建/移除桌面「Yggdrasil 控制台.lnk」，快捷方式带 `-NoExit`）均继续保留。

注意事项：
- 自启 `.lnk` 与桌面快捷方式内记录的都是**绝对路径**；仓库目录迁移后请在新位置重新双击一次 `toggle_autostart.bat`（先关再开，或直接在新机开）并重新运行 `create_desktop_shortcut.ps1`。
- 迁移 `.ygg_data/` 时可一并带上 `ui_settings.json` 保留开关偏好；若迁移前在运行后台，先运行 `stop_ygg.bat` 确保 SQLite WAL 落盘并清理 `ui.pid`。
- 控制台默认只绑定本地回环地址 `127.0.0.1`，请勿改为 `0.0.0.0` 暴露到局域网（页面无鉴权，仅供本机使用）。
- 「一键全站采集」与自动采集共用非阻塞互斥锁防并发重入；单站「体检」走临时隔离库不污染正式任务台账；热库与任务列表只读查询使用 `PRAGMA query_only = ON`；「归档历史数据」需同时安装 `[lake]`（缺 `pyarrow` 时按钮结果条会直接给出 `.[lake]` 安装提示）。
