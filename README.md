# Yggdrasil

本地优先、模块化的个人网页数据采集基础设施：一个 monorepo 共享核心能力、站点插件彼此隔离，
既能统一日常采集，也能通过 `ygg-export` 把任意站点拆包成最小、可独立交付客户的 Python 包。

## 1. 安装与环境

运行环境：Windows + Conda 环境 `Yggdrasil`（Python 3.11）。在仓库根目录执行：

```powershell
# 首次建环境（或用 environment.yml 直接创建）：
conda env create -f environment.yml
conda activate Yggdrasil

# 已有 Yggdrasil 环境时安装/更新日常全套依赖（http + excel + lake + ui + dev）：
python -m pip install -e ".[all]"
```

- 可选依赖组：`[http]`（httpx + curl-cffi）、`[excel]`、`[lake]`（pyarrow + zstandard）、`[ui]`（fastapi + uvicorn，本地网页控制台）、`[browser]`、`[media]`、`[dev]`。核心默认依赖与 `ygg-export` 均不强依赖 `pyarrow` 或 `fastapi`。
- 新机器完整 3 步迁移、缺包降级行为与 PowerShell 避坑指南见 **`docs/MIGRATION.md`**。

## 2. 日常最常用命令

全局选项：`--data-dir`（env `YGG_DATA_DIR`，默认 `./.ygg_data`）、`--sites-dir`（默认 `./sites`）。

```powershell
ygg site list                                   # 查看合法站点插件
ygg site test <site_id> --save-debug             # 单站即时体检（隔离执行，不写正式任务队列）
ygg site new <site_id> --mode lite --worker graph # 脚手架新建站点插件
ygg schedule run --once                         # 定时发条派一轮单（幂等时间桶去重）
ygg run --worker watch -c 4                     # 4 线程并发跑 watch（同站共享限速与熔断）
ygg status                                      # 查看任务状态统计、记录数与最近事件
ygg storage stats                               # 查看四层空间占用、表行数与冷湖水位线
ygg storage gc --dry-run                        # 预演空间回收（archive/rollup 同样支持 --dry-run）
ygg docs sync --check                           # 检查自动文档是否与代码同步
```

> 完整子命令、参数与选项清单请查阅自动生成的 **`docs/CLI_REFERENCE.md`**（`ygg <cmd> --help` 亦可查看）；各站点代理模式、限速与定时计划见 **`docs/SITES_CATALOG.md`**。修改命令或 manifest 后请运行 `ygg docs sync` 刷新文档。

## 3. 本地网页控制台：双击即用 + 内置自动定时采集（可选 `[ui]`）

日常零命令行用法——在文件管理器里双击 `scripts/` 下对应 `.bat` 即可（需先安装 `.[all]` 或 `.[ui]`）：

| 双击脚本 | 作用 |
| --- | --- |
| `scripts/start_ygg.bat` | 检查 `http://127.0.0.1:8765/api/health`，已在运行则直接开网页；未运行则用 Conda `Yggdrasil` 环境的 **`pythonw.exe`** 无黑框静默启动，日志写入 `.ygg_data/logs/ui.log`，就绪后自动打开浏览器 |
| `scripts/stop_ygg.bat` | 一键停止后台：优先调 `POST /api/system/shutdown` 优雅退出并清理 `ui.pid`，超时再按 PID 安全兜底结束 |
| `scripts/toggle_autostart.bat` | 一键开启/关闭开机自启：在当前用户启动文件夹创建或移除 `Yggdrasil 后台自启.lnk`（指向 `pythonw.exe -m yggdrasil ui --no-browser`，工作目录为仓库根目录，开机纯静默不弹黑框也不弹浏览器），并提示当前自启状态；也可手动拖放该 `.lnk` 调整 |

- **网页内嵌定时开关**：页面顶栏提供「自动定时采集：已开启 / 已关闭」开关、检查间隔（默认 30 分钟）与「每日自动维护」开关，实时显示上次自动执行时间。开启时后台启动约 1 分钟做首次检查；采集依靠底座时间桶天然去重（关机错点后开机可补抓当前周期），维护每天最多自动执行一次 `archive + gc`。设置保存在 `.ygg_data/ui_settings.json`。
- 网页功能：一键全站采集、清理过期缓存（只删 14 天前临时快照与旧日志，绝不删榜单数据）、归档历史数据（90 天前旧数据压进冷库）——「先看效果（不真删/不真改）」默认勾选；另有单站隔离体检、榜单只读搜索、异常任务标红与右上角「? 使用说明」弹窗。

原有命令行与 PowerShell 启动方式完整保留（供未来上云或调试使用）：

```powershell
ygg ui                                          # 默认 http://127.0.0.1:8765，自动开浏览器（--no-browser 关闭；含同样的后台自动定时）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\launch_ui.ps1   # 前台窗口运行，便于直接看控制台日志
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create_desktop_shortcut.ps1 # 可选：生成桌面快捷方式
```

## 4. Windows 无人值守定时采集（可选高级方案）

控制台自带的「自动定时采集」已能满足日常需求，以下 PowerShell 计划任务脚本保留为可选独立方案（无需开网页后台）：

无需预先 `conda activate` 或手动配置代理（读取 `.env`，未配置代理时默认 `http://127.0.0.1:7897`），日志写入 `.ygg_data/logs/daily.log`：

```powershell
# 手动跑一轮采集；加 -Maintenance 顺带执行 storage archive 与 storage gc
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_daily_collect.ps1 -Maintenance

# 注册每天 12:00 自动采集（可用 -Time "08:30" 改时间、-Uninstall 卸载）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_scheduled_task.ps1 -Time "12:00"
```

## 5. 商业拆包交付（`ygg-export`）

```powershell
ygg-export <site_id> --out ./deliver/pkg --sink csv --plan-only   # 预览裁剪清单（不落盘）
ygg-export <site_id> --out ./deliver/pkg --sink excel --overwrite # 生成独立交付包
```

交付包只包含目标站点所需的最小核心模块、声明的 capability 与依赖，绝不夹带其他站点、`.env`、cookies 或运行时数据库。

## 6. 文档导航与测试

| 需求 | 入口 |
| --- | --- |
| 跨窗口架构地图（目录红线、端到端数据流、避坑录） | **`docs/ARCHITECTURE_MAP.md`** |
| 当前进度与各切片验收记录 | **`HANDOFF.md`** |
| 全部 CLI 命令 / 站点与存储策略表（自动生成） | **`docs/CLI_REFERENCE.md`**、**`docs/SITES_CATALOG.md`** |
| 写站点插件（AI 速查单） / 下游接冷湖契约 | `docs/PLUGIN_API.md` / `docs/LAKE_CONTRACT.md` |
| 迁机与依赖环境 / 核心协议与规则 | `docs/MIGRATION.md` / `docs/spec.md`、`docs/rules/` |

```powershell
ruff check src sites tests
pytest -q
```

测试默认全离线（站点测试推荐 `yggdrasil.testing`），其中包含 AST 导入边界审计、脱离母仓的 `ygg-export` 黑盒冒烟与文档防漂移测试。
