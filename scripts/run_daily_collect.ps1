#Requires -Version 5.1
<#
.SYNOPSIS
    Yggdrasil 每日无人值守采集脚本（供 Windows 任务计划程序或手动调用）。

.DESCRIPTION
    1. 自动定位 Conda `Yggdrasil` 环境的 python.exe（不依赖当前终端已执行 conda activate）。
    2. 读取仓库根目录 `.env`（KEY=VALUE 格式）写入当前进程环境变量；
       代理仅取自当前环境变量或 .env（YGG_HTTP_PROXY / YGG_HTTPS_PROXY），
       未配置时保持直连（由环境决定），不注入任何硬编码代理。
    3. 依次静默执行 `schedule run --once` 与 `run --worker watch -c 4`。
    4. 加 `-Maintenance` 开关时，额外执行 `storage archive` 与 `storage gc`。
    日志统一追加写入 `<数据目录>/logs/daily.log`（默认 `.ygg_data/logs/daily.log`）。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_daily_collect.ps1 -Maintenance
#>
[CmdletBinding()]
param(
    [switch]$Maintenance
)

Set-StrictMode -Version 2.0

# 脚本位于 <repo>/scripts/run_daily_collect.ps1，仓库根目录即上一级目录。
$RepoRoot = Split-Path $PSScriptRoot -Parent
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-LogLine {
    param([string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return }
    $path = $script:LogFile
    $dir = Split-Path $path -Parent
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    [System.IO.File]::AppendAllText($path, $Text.TrimEnd("`r", "`n") + [Environment]::NewLine, $utf8NoBom)
}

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

# ---------------------------------------------------------------------------
# 1. 定位 Python 解释器并准备日志目录
# ---------------------------------------------------------------------------
$PythonExe = Find-YggdrasilPython
if (-not $PythonExe) {
    Write-Error "未找到 Conda 环境 'Yggdrasil' 的 python.exe，请先执行 conda env create -f environment.yml。"
    exit 1
}

# 2. 读取仓库根目录 .env（不覆盖当前进程已显式存在的非空变量？默认以 .env 为准覆盖注入）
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

# 代理仅取自环境变量或 .env；未配置时保持直连（由环境决定）
if ($env:YGG_HTTP_PROXY -and -not $env:YGG_HTTPS_PROXY) { $env:YGG_HTTPS_PROXY = $env:YGG_HTTP_PROXY }
$ProxyDisplay = "未配置代理（直连 / 由环境决定）"
if ($env:YGG_HTTP_PROXY) { $ProxyDisplay = $env:YGG_HTTP_PROXY }
elseif ($env:YGG_HTTPS_PROXY) { $ProxyDisplay = $env:YGG_HTTPS_PROXY }

# 确保子进程管道输出为 UTF-8，避免日志中文乱码
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

# 数据目录：优先采用 .env / 环境中的 YGG_DATA_DIR（相对路径按仓库根目录解析），否则用 .ygg_data
$DataDir = $env:YGG_DATA_DIR
if (-not $DataDir) {
    $DataDir = Join-Path $RepoRoot ".ygg_data"
} elseif (-not [System.IO.Path]::IsPathRooted($DataDir)) {
    $DataDir = Join-Path $RepoRoot $DataDir
}
$script:LogFile = Join-Path (Join-Path $DataDir "logs") "daily.log"

# ---------------------------------------------------------------------------
# 单步执行辅助：分别重定向 stdout/stderr 到临时文件，避免 PS 5.1 原生重定向编码混杂
# ---------------------------------------------------------------------------
function Invoke-YggStep {
    param([string[]]$YggArgs, [string]$StepLabel)
    $display = ($YggArgs -join " ")
    Write-LogLine ("[{0}] ===== START {1}: ygg {2} =====" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $StepLabel, $display)

    $tmpOut = [System.IO.Path]::GetTempFileName()
    $tmpErr = [System.IO.Path]::GetTempFileName()
    $code = 1
    try {
        $proc = Start-Process -FilePath $PythonExe -ArgumentList $YggArgs -WorkingDirectory $RepoRoot -NoNewWindow -Wait -PassThru -RedirectStandardOutput $tmpOut -RedirectStandardError $tmpErr
        $outText = [System.IO.File]::ReadAllText($tmpOut, [System.Text.Encoding]::UTF8)
        $errText = [System.IO.File]::ReadAllText($tmpErr, [System.Text.Encoding]::UTF8)
        if ($outText) { Write-LogLine $outText }
        if ($errText) { Write-LogLine ("[stderr] " + $errText) }
        $code = $proc.ExitCode
    } catch {
        Write-LogLine ("[{0}] EXCEPTION in {1}: {2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $StepLabel, $_.Exception.Message)
        $code = 1
    } finally {
        Remove-Item -LiteralPath $tmpOut, $tmpErr -Force -ErrorAction SilentlyContinue
    }

    Write-LogLine ("[{0}] ===== END {1}: exit_code={2} =====" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $StepLabel, $code)
    return $code
}

Write-LogLine ("[{0}] ******** 每日采集批次启动 (Maintenance={1}, Proxy={2}) ********" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), [bool]$Maintenance, $ProxyDisplay)

$exitCode = 0

# 步骤 1：定时发条派单一次
$rc = Invoke-YggStep -YggArgs @("schedule", "run", "--once") -StepLabel "schedule_run_once"
if ($rc -ne 0) { $exitCode = $rc }

# 步骤 2：watch 4 线程并发消费任务（队列排空后自动退出）
$rc = Invoke-YggStep -YggArgs @("run", "--worker", "watch", "-c", "4") -StepLabel "run_watch"
if ($rc -ne 0) { $exitCode = $rc }

# 可选维护步骤：冷层归档 + 空间回收
if ($Maintenance) {
    $rc = Invoke-YggStep -YggArgs @("storage", "archive") -StepLabel "storage_archive"
    if ($rc -ne 0) { $exitCode = $rc }

    $rc = Invoke-YggStep -YggArgs @("storage", "gc") -StepLabel "storage_gc"
    if ($rc -ne 0) { $exitCode = $rc }
}

Write-LogLine ("[{0}] ******** 每日采集批次结束，最终退出码={1} ********" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $exitCode)
exit $exitCode
