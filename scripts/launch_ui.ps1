#Requires -Version 5.1
<#
.SYNOPSIS
    一键启动 Yggdrasil 温润米纸本地控制台（ygg ui）。

.DESCRIPTION
    1. 无需预激活 Conda：自动定位 Conda 环境 `Yggdrasil` 的 python.exe。
    2. 读取仓库根目录 `.env`；代理仅取自当前环境变量或 .env（YGG_HTTP_PROXY /
       YGG_HTTPS_PROXY），未配置时保持直连（由环境决定），不注入任何硬编码代理。
    3. 切换工作目录到仓库根目录，前台执行 `python -m yggdrasil ui --host 127.0.0.1 --port 8765`
       （默认会自动用浏览器打开本地页面；按 Ctrl+C 或直接关闭窗口停止服务）。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\launch_ui.ps1

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\launch_ui.ps1 -Port 8765 -NoBrowser
#>
[CmdletBinding()]
param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8765,
    [switch]$NoBrowser
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path $PSScriptRoot -Parent

function Find-YggdrasilPython {
    <# 按优先级查找 Conda 环境 Yggdrasil 的 python.exe，找不到返回 $null。 #>
    $candidates = New-Object System.Collections.Generic.List[string]

    # 途径 1：conda env list --json（最权威）
    $condaCmd = Get-Command conda.bat, conda.exe, conda -ErrorAction SilentlyContinue | Select-Object -First 1
    $condaSources = New-Object System.Collections.Generic.List[string]
    if ($condaCmd) {
        $condaSources.Add($condaCmd.Source)
        try {
            $envListJson = (& $condaCmd.Source env list --json 2>$null | Out-String) | ConvertFrom-Json
            foreach ($prefix in $envListJson.envs) {
                if ((Split-Path $prefix -Leaf) -eq "Yggdrasil") {
                    $candidates.Add((Join-Path $prefix "python.exe"))
                }
            }
        } catch {
            # 忽略 conda 查询异常，继续走文件系统回退
        }
    }

    # 若当前进程 PATH 未刷新出 conda（如桌面快捷方式直接拉起），从用户/系统持久 PATH 补充搜索
    foreach ($scope in @("User", "Machine")) {
        $persistedPath = [Environment]::GetEnvironmentVariable("Path", $scope)
        if (-not $persistedPath) { continue }
        foreach ($entry in ($persistedPath -split ";")) {
            if ([string]::IsNullOrWhiteSpace($entry)) { continue }
            $clean = $entry.Trim().Trim('"')
            $condaBat = Join-Path $clean "conda.bat"
            $condabinBat = Join-Path $clean "condabin\conda.bat"
            if (Test-Path -LiteralPath $condaBat) { $condaSources.Add($condaBat) }
            if (Test-Path -LiteralPath $condabinBat) { $condaSources.Add($condabinBat) }
        }
    }

    # 途径 2：由 conda 可执行文件路径向上回溯寻找同级 envs\Yggdrasil\python.exe
    foreach ($src in $condaSources) {
        $dir = Split-Path $src -Parent
        for ($i = 0; $i -lt 7 -and $dir; $i++) {
            $candidates.Add((Join-Path $dir "envs\Yggdrasil\python.exe"))
            $parent = Split-Path $dir -Parent
            if (-not $parent -or $parent -eq $dir) { break }
            $dir = $parent
        }
    }

    # 途径 3：常见默认安装位置与 CONDA_EXE 环境变量
    $bases = @()
    if ($env:CONDA_EXE) { $bases += (Split-Path (Split-Path $env:CONDA_EXE -Parent) -Parent) }
    $homeDir = if ($env:USERPROFILE) { $env:USERPROFILE } else { [Environment]::GetFolderPath("UserProfile") }
    if ($homeDir) {
        $bases += @("$homeDir\miniconda3", "$homeDir\Miniconda3", "$homeDir\anaconda3", "$homeDir\Anaconda3", "$homeDir\miniforge3")
        $candidates.Add((Join-Path $homeDir ".conda\envs\Yggdrasil\python.exe"))
    }
    if ($env:ProgramData) { $bases += @("$env:ProgramData\miniconda3", "$env:ProgramData\anaconda3") }
    foreach ($b in $bases) {
        $candidates.Add((Join-Path $b "envs\Yggdrasil\python.exe"))
    }

    foreach ($py in $candidates) {
        if ($py -and (Test-Path -LiteralPath $py)) {
            return (Resolve-Path -LiteralPath $py).Path
        }
    }
    return $null
}

# 1. 定位 Conda `Yggdrasil` 解释器
$PythonExe = Find-YggdrasilPython
if (-not $PythonExe) {
    Write-Host "未找到 Conda 环境 'Yggdrasil' 的 python.exe，请先执行 conda env create -f environment.yml。" -ForegroundColor Red
    exit 1
}

# 2. 读取仓库根目录 .env（KEY=VALUE，支持引号与 export 前缀）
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

$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

# 3. 在前台启动本地控制台（相对路径 .ygg_data / sites 均按仓库根目录解析）
Set-Location -LiteralPath $RepoRoot
$pyArgs = @("-m", "yggdrasil", "ui", "--host", $BindHost, "--port", "$Port")
if ($NoBrowser) { $pyArgs += "--no-browser" }

Write-Host "正在启动 Yggdrasil 本地控制台（Python: $PythonExe）..." -ForegroundColor Cyan
Write-Host ("代理：{0}" -f $ProxyDisplay) -ForegroundColor DarkGray
Write-Host "命令：python $($pyArgs -join ' ')" -ForegroundColor DarkGray
& $PythonExe @pyArgs
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Host "控制台退出（ExitCode=$code）。若提示缺少 [ui] 依赖，请运行：$PythonExe -m pip install -e `".[ui]`"" -ForegroundColor Yellow
}
exit $code
