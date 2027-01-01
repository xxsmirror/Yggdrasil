#Requires -Version 5.1
<#
.SYNOPSIS
    Yggdrasil 长文语料库独立采集脚本（固定使用 .ygg_corpus，与 .ygg_data 物理隔离）。

.DESCRIPTION
    1. 将 YGG_DATA_DIR 强制固定为仓库根目录下的 .ygg_corpus（覆盖 .env 中的同名配置），
       所有 tasks/records/events/artifacts 均落在该独立目录，绝不触碰 .ygg_data。
    2. 自动定位 Conda `Yggdrasil` 环境的 python.exe，并读取仓库根目录 .env；
       代理仅从当前环境变量或 .env 读取（YGG_HTTP_PROXY / YGG_HTTPS_PROXY），
       未配置时保持直连（由环境决定），脚本不会注入任何硬编码代理地址。
    3. 默认动作：向 .ygg_corpus 独立任务队列插入一条语料抓取任务（通过
       `--payload-json` 透传 {"limit": N}），并启动 worker 仅消费当前站点任务。
    4. -Stats 只读查看 .ygg_corpus 独立库统计（ygg storage stats）。
    5. -Limit 同时透传给 crawl 的 payload.limit，`ygg run --max-tasks` 使用足够大的
       消费上限（至少 1000）以完整排空当前站点的 crawl + fetch_article 任务链，避免队列积压。

.PARAMETER Site
    目标长文站点插件 id（仓库 sites/<site_id>/ 必须存在）。
.PARAMETER Action
    站点 action 名称，默认 crawl。
.PARAMETER Limit
    单次安全上限，默认 5（先抓 3~5 篇验货，确认后再调大）。
.PARAMETER Concurrency
    worker 并发线程数，默认 2。
.PARAMETER Stats
    只查看 .ygg_corpus 独立库统计，不入队也不执行抓取。
.PARAMETER Worker
    worker 类型（watch | graph | media），默认 graph。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_corpus.ps1 -Site core_econ -Action crawl -Limit 5 -Concurrency 2
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_corpus.ps1 -Stats
#>
[CmdletBinding()]
param(
    [string]$Site,
    [string]$Action = "crawl",
    [int]$Limit = 5,
    [int]$Concurrency = 2,
    [switch]$Stats,
    [ValidateSet("watch", "graph", "media")]
    [string]$Worker = "graph"
)

Set-StrictMode -Version 2.0

# 脚本位于 <repo>/scripts/run_corpus.ps1，仓库根目录即上一级目录。
$RepoRoot = Split-Path $PSScriptRoot -Parent
$CorpusDir = Join-Path $RepoRoot ".ygg_corpus"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Find-YggdrasilPython {
    <# 按优先级查找 Conda 环境 Yggdrasil 的解释器路径，找不到返回 $null。 #>
    $candidates = New-Object System.Collections.Generic.List[string]

    # 途径 1：conda env list --json（最权威，兼容自定义安装盘符与环境目录）
    $condaCmd = Get-Command conda.bat, conda.exe, conda -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($condaCmd) {
        try {
            $envListJson = (& $condaCmd.Source env list --json 2>$null | Out-String) | ConvertFrom-Json
            foreach ($prefix in $envListJson.envs) {
                if ((Split-Path $prefix -Leaf) -eq "Yggdrasil") {
                    $candidates.Add((Join-Path $prefix "python.exe"))
                }
            }
        } catch {
            # 忽略 conda 命令异常，继续尝试文件系统回退路径
        }

        # 途径 2：由 conda 可执行文件路径向上回溯寻找同级 envs\Yggdrasil\python.exe
        $dir = Split-Path $condaCmd.Source -Parent
        for ($i = 0; $i -lt 5 -and $dir; $i++) {
            $candidates.Add((Join-Path $dir "envs\Yggdrasil\python.exe"))
            $parent = Split-Path $dir -Parent
            if (-not $parent -or $parent -eq $dir) { break }
            $dir = $parent
        }
    }

    # 途径 3：常见默认安装位置与 CONDA_EXE 环境变量
    $bases = @()
    if ($env:CONDA_EXE) { $bases += (Split-Path (Split-Path $env:CONDA_EXE -Parent) -Parent) }
    if ($env:USERPROFILE) { $bases += @("$env:USERPROFILE\miniconda3", "$env:USERPROFILE\anaconda3") }
    if ($env:ProgramData) { $bases += @("$env:ProgramData\miniconda3", "$env:ProgramData\anaconda3") }
    foreach ($b in $bases) {
        $candidates.Add((Join-Path $b "envs\Yggdrasil\python.exe"))
    }

    foreach ($py in $candidates) {
        if (Test-Path -LiteralPath $py) {
            return (Resolve-Path -LiteralPath $py).Path
        }
    }
    return $null
}

function Write-CorpusLog {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return }
    $logFile = Join-Path (Join-Path $CorpusDir "logs") "corpus.log"
    $logDir = Split-Path $logFile -Parent
    if (-not (Test-Path -LiteralPath $logDir)) {
        New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    }
    [System.IO.File]::AppendAllText($logFile, $Text.TrimEnd("`r", "`n") + [Environment]::NewLine, $utf8NoBom)
}

# ---------------------------------------------------------------------------
# 1. 定位 Python 解释器
# ---------------------------------------------------------------------------
$PythonExe = Find-YggdrasilPython
if (-not $PythonExe) {
    Write-Error "未找到 Conda 环境 'Yggdrasil' 的 python.exe，请先执行 conda env create -f environment.yml。"
    exit 1
}

# ---------------------------------------------------------------------------
# 2. 读取仓库根目录 .env（KEY=VALUE），代理仅取自环境变量或 .env
# ---------------------------------------------------------------------------
$envFile = Join-Path $RepoRoot ".env"
if (Test-Path -LiteralPath $envFile) {
    foreach ($rawLine in Get-Content -LiteralPath $envFile -Encoding UTF8) {
        $line = $rawLine.Trim()
        if (-not $line -or $line.StartsWith("#")) { continue }
        if ($line.StartsWith("export ")) { $line = $line.Substring(7).Trim() }
        $eq = $line.IndexOf("=")
        if ($eq -lt 1) { continue }
        $key = $line.Substring(0, $eq).Trim()
        $val = $line.Substring($eq + 1).Trim()
        if ($val.Length -ge 2 -and (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'")))) {
            $val = $val.Substring(1, $val.Length - 2)
        }
        Set-Item -Path ("Env:" + $key) -Value $val
    }
}
if ($env:YGG_HTTP_PROXY -and -not $env:YGG_HTTPS_PROXY) { $env:YGG_HTTPS_PROXY = $env:YGG_HTTP_PROXY }
$ProxyDisplay = "未配置代理（直连 / 由环境决定）"
if ($env:YGG_HTTP_PROXY) { $ProxyDisplay = $env:YGG_HTTP_PROXY }
elseif ($env:YGG_HTTPS_PROXY) { $ProxyDisplay = $env:YGG_HTTPS_PROXY }

$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

# 3. 强制固定语料库数据目录（覆盖 .env / 环境中可能残余的 YGG_DATA_DIR）
$env:YGG_DATA_DIR = $CorpusDir

$script:LastYggExitCode = 1

function Invoke-YggCli {
    param([string[]]$YggArgs)
    $allArgs = @("-m", "yggdrasil", "--data-dir", $CorpusDir) + $YggArgs
    Write-Host ("$ python -m yggdrasil --data-dir " + $CorpusDir + " " + ($YggArgs -join " ")) -ForegroundColor DarkGray
    Write-CorpusLog ("[{0}] $ ygg {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), ($YggArgs -join " "))
    & $PythonExe @allArgs
    if (Test-Path Variable:LASTEXITCODE) {
        $script:LastYggExitCode = $LASTEXITCODE
    } else {
        $script:LastYggExitCode = 1
    }
    Write-CorpusLog ("[{0}] exit_code={1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $script:LastYggExitCode)
}

# ---------------------------------------------------------------------------
# 4. -Stats：只读查看 .ygg_corpus 独立库统计
# ---------------------------------------------------------------------------
if ($Stats) {
    Invoke-YggCli @("storage", "stats")
    exit $script:LastYggExitCode
}

# ---------------------------------------------------------------------------
# 5. 参数校验与单站语料抓取
# ---------------------------------------------------------------------------
if ([string]::IsNullOrWhiteSpace($Site)) {
    Write-Host "请通过 -Site 指定目标长文站点插件 id，或使用 -Stats 查看 .ygg_corpus 独立库统计。" -ForegroundColor Yellow
    Write-Host "示例: .\scripts\run_corpus.ps1 -Site core_econ -Action crawl -Limit 5 -Concurrency 2" -ForegroundColor Yellow
    exit 1
}
if ($Limit -lt 1) {
    Write-Host "-Limit 必须为 >= 1 的整数。" -ForegroundColor Red
    exit 1
}
if ($Concurrency -lt 1) {
    Write-Host "-Concurrency 必须为 >= 1 的整数。" -ForegroundColor Red
    exit 1
}

$manifestPath = Join-Path (Join-Path (Join-Path $RepoRoot "sites") $Site) "manifest.yaml"
if (-not (Test-Path -LiteralPath $manifestPath)) {
    Write-Host ("未找到站点插件 manifest：{0}" -f $manifestPath) -ForegroundColor Red
    exit 1
}

Write-Host ("语料库独立数据目录：{0}" -f $CorpusDir) -ForegroundColor Cyan
Write-Host ("代理：{0}" -f $ProxyDisplay) -ForegroundColor DarkGray
Write-CorpusLog ("[{0}] proxy={1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $ProxyDisplay)

# PowerShell 5 原生参数传递会吞掉未转义的内部双引号，这里将 JSON 内部引号转义后交给 python。
$payloadJson = '{\"limit\":' + $Limit + '}'
Invoke-YggCli @("enqueue", $Site, "--worker", $Worker, "--action", $Action, "--payload-json", $payloadJson)
if ($script:LastYggExitCode -ne 0) {
    Write-Host ("入队失败（exit_code={0}）。" -f $script:LastYggExitCode) -ForegroundColor Red
    exit $script:LastYggExitCode
}

$maxTasks = [Math]::Max(1000, $Limit * 2 + 10)
Write-Host ("已透传 payload.limit={0}；消费上限 --max-tasks={1}，仅处理站点 {2}。" -f $Limit, $maxTasks, $Site) -ForegroundColor DarkGray
Invoke-YggCli @("run", "--worker", $Worker, "--site", $Site, "--concurrency", "$Concurrency", "--max-tasks", "$maxTasks")
exit $script:LastYggExitCode

