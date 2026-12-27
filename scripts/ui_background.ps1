#Requires -Version 5.1
<#
.SYNOPSIS
    Shared implementation for start_ygg.bat, stop_ygg.bat and toggle_autostart.bat.
.DESCRIPTION
    - start: checks /api/health, otherwise launches Conda Yggdrasil pythonw.exe silently
      with stdout/stderr appended to <DataDir>/logs/ui.log, waits for readiness and opens browser.
    - stop: calls POST /api/system/shutdown first, falls back to verified <DataDir>/ui.pid.
    - toggle-autostart: creates/removes "Yggdrasil 后台自启.lnk" in the current user's Startup folder.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("start", "stop", "toggle-autostart")]
    [string]$Action,
    [string]$RepoRoot,
    [string]$DataDir,
    [int]$Port = 8765,
    [string]$StartupDir,
    [switch]$NoBrowser
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Stop"

if (-not $RepoRoot) {
    $RepoRoot = Split-Path $PSScriptRoot -Parent
}
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
if (-not $DataDir) {
    $DataDir = Join-Path $RepoRoot ".ygg_data"
}
$DataDir = [IO.Path]::GetFullPath($DataDir)
$BaseUrl = "http://127.0.0.1:$Port"
$PidFile = Join-Path $DataDir "ui.pid"

function Find-YggdrasilPythonw {
    <# Locate pythonw.exe inside Conda environment Yggdrasil without needing activation. #>
    if ($env:YGG_PYTHONW -and (Test-Path -LiteralPath $env:YGG_PYTHONW)) {
        return (Resolve-Path -LiteralPath $env:YGG_PYTHONW).Path
    }

    $candidates = New-Object System.Collections.Generic.List[string]
    $condaSources = New-Object System.Collections.Generic.List[string]
    $condaCmd = Get-Command conda.bat, conda.exe, conda -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($condaCmd) {
        $condaSources.Add($condaCmd.Source)
        try {
            $envListJson = (& $condaCmd.Source env list --json 2>$null | Out-String) | ConvertFrom-Json
            foreach ($prefix in $envListJson.envs) {
                if ((Split-Path $prefix -Leaf) -eq "Yggdrasil") {
                    $candidates.Add((Join-Path $prefix "pythonw.exe"))
                }
            }
        } catch {
            # Ignore conda query failures and fall back to filesystem search.
        }
    }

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

    foreach ($src in $condaSources) {
        $dir = Split-Path $src -Parent
        for ($i = 0; $i -lt 7 -and $dir; $i++) {
            $candidates.Add((Join-Path $dir "envs\Yggdrasil\pythonw.exe"))
            $parent = Split-Path $dir -Parent
            if (-not $parent -or $parent -eq $dir) { break }
            $dir = $parent
        }
    }

    $bases = @()
    if ($env:CONDA_EXE) { $bases += (Split-Path (Split-Path $env:CONDA_EXE -Parent) -Parent) }
    $homeDir = if ($env:USERPROFILE) { $env:USERPROFILE } else { [Environment]::GetFolderPath("UserProfile") }
    if ($homeDir) {
        $bases += @("$homeDir\miniconda3", "$homeDir\Miniconda3", "$homeDir\anaconda3", "$homeDir\Anaconda3", "$homeDir\miniforge3")
        $candidates.Add((Join-Path $homeDir ".conda\envs\Yggdrasil\pythonw.exe"))
    }
    if ($env:ProgramData) { $bases += @("$env:ProgramData\miniconda3", "$env:ProgramData\anaconda3") }
    foreach ($b in $bases) {
        $candidates.Add((Join-Path $b "envs\Yggdrasil\pythonw.exe"))
    }

    foreach ($pyw in $candidates) {
        if ($pyw -and (Test-Path -LiteralPath $pyw)) {
            return (Resolve-Path -LiteralPath $pyw).Path
        }
    }
    return $null
}

function Test-UiHealth {
    try {
        $resp = Invoke-RestMethod -Uri ($BaseUrl + "/api/health") -TimeoutSec 2 -UseBasicParsing
        return ($resp.status -eq "ok")
    } catch {
        return $false
    }
}

function Start-YggBackground {
    if (Test-UiHealth) {
        Write-Host "Yggdrasil 后台服务已经在运行（$BaseUrl），直接为你打开网页。" -ForegroundColor Green
        if (-not $NoBrowser) { Start-Process $BaseUrl }
        exit 0
    }

    $pythonw = Find-YggdrasilPythonw
    if (-not $pythonw) {
        Write-Host "未找到 Conda 环境 Yggdrasil 自带的 pythonw.exe，请先确认环境已安装。" -ForegroundColor Red
        exit 1
    }

    $logsDir = Join-Path $DataDir "logs"
    New-Item -ItemType Directory -Force -Path $logsDir | Out-Null
    $logFile = Join-Path $logsDir "ui.log"
    Add-Content -LiteralPath $logFile -Value ("`r`n==== " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss") + " 启动 Yggdrasil 后台 ====") -Encoding UTF8

    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUTF8 = "1"

    # pythonw.exe is a GUI-subsystem binary (never allocates a console window).
    # cmd /c only redirects both stdout and stderr into a single ui.log file.
    $pyArgs = '"{0}" -m yggdrasil --data-dir "{1}" ui --host 127.0.0.1 --port {2} --no-browser >> "{3}" 2>&1' -f `
        $pythonw, $DataDir, $Port, $logFile
    $cmdWrapped = '"' + $pyArgs + '"'
    Start-Process -FilePath $env:ComSpec -ArgumentList @('/d', '/c', $cmdWrapped) `
        -WindowStyle Hidden -WorkingDirectory $RepoRoot | Out-Null

    Write-Host "正在后台静默启动 Yggdrasil（pythonw.exe 无黑框模式），请稍候…" -ForegroundColor Cyan
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt 45) {
        if (Test-UiHealth) {
            Write-Host "后台服务已就绪：$BaseUrl" -ForegroundColor Green
            Write-Host "运行日志：$logFile"
            if (-not $NoBrowser) { Start-Process $BaseUrl }
            exit 0
        }
        Start-Sleep -Milliseconds 500
    }

    Write-Host "等待后台服务就绪超时（45 秒）。最近日志如下：" -ForegroundColor Red
    if (Test-Path -LiteralPath $logFile) {
        Get-Content -LiteralPath $logFile -Tail 20 -Encoding UTF8 | ForEach-Object { Write-Host $_ }
    }
    exit 1
}

function Stop-YggBackground {
    if (Test-UiHealth) {
        Write-Host "正在请求后台服务优雅退出（POST /api/system/shutdown）…" -ForegroundColor Cyan
        try {
            Invoke-RestMethod -Method Post -Uri ($BaseUrl + "/api/system/shutdown") `
                -Body "{}" -ContentType "application/json" -TimeoutSec 5 -UseBasicParsing | Out-Null
        } catch {
            Write-Host "优雅关停接口未响应，将尝试使用 PID 文件兜底。" -ForegroundColor Yellow
        }
        $sw = [Diagnostics.Stopwatch]::StartNew()
        while ($sw.Elapsed.TotalSeconds -lt 12 -and (Test-UiHealth)) {
            Start-Sleep -Milliseconds 400
        }
    }

    if (-not (Test-UiHealth)) {
        if (Test-Path -LiteralPath $PidFile) {
            Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        }
        Write-Host "Yggdrasil 后台服务已停止（PID 文件已清理）。" -ForegroundColor Green
        exit 0
    }

    # Fallback: only kill a PID from ui.pid after verifying it is our python/pythonw process.
    if (Test-Path -LiteralPath $PidFile) {
        $rawPid = (Get-Content -LiteralPath $PidFile -Raw -Encoding UTF8).Trim()
        $pidNum = 0
        $cim = $null
        if ([int]::TryParse($rawPid, [ref]$pidNum) -and $pidNum -gt 0) {
            $cim = Get-CimInstance Win32_Process -Filter ("ProcessId = " + $pidNum) -ErrorAction SilentlyContinue
            if ($cim -and ($cim.Name -match '^pythonw?\.exe$') -and ($cim.CommandLine -like '*yggdrasil*')) {
                Write-Host ("优雅关停超时，按 ui.pid 结束 Yggdrasil 后台进程 PID=" + $pidNum) -ForegroundColor Yellow
                Stop-Process -Id $pidNum -Force -ErrorAction SilentlyContinue
                Start-Sleep -Seconds 1
            } else {
                Write-Host "ui.pid 指向的进程不存在或不是 Yggdrasil 进程，已安全跳过强制结束。" -ForegroundColor Yellow
            }
        }
        $aliveAfter = $false
        if ($pidNum -gt 0) {
            $aliveAfter = [bool](Get-Process -Id $pidNum -ErrorAction SilentlyContinue)
        }
        if (-not $aliveAfter) {
            Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        }
    }

    if (-not (Test-UiHealth)) {
        Write-Host "Yggdrasil 后台服务已停止。" -ForegroundColor Green
        exit 0
    }
    Write-Host "未能确认后台服务已停止，请在任务管理器中检查 pythonw.exe。" -ForegroundColor Red
    exit 1
}

function Toggle-YggAutostart {
    if (-not $StartupDir) {
        $StartupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
    }
    $shortcutPath = Join-Path $StartupDir "Yggdrasil 后台自启.lnk"

    if (Test-Path -LiteralPath $shortcutPath) {
        Remove-Item -LiteralPath $shortcutPath -Force
        Write-Host "已移除开机自启快捷方式：$shortcutPath" -ForegroundColor Yellow
        Write-Host "当前开机自启状态：已关闭" -ForegroundColor Green
    } else {
        $pythonw = Find-YggdrasilPythonw
        if (-not $pythonw) {
            Write-Host "未找到 Conda 环境 Yggdrasil 自带的 pythonw.exe，无法创建自启快捷方式。" -ForegroundColor Red
            exit 1
        }
        New-Item -ItemType Directory -Force -Path $StartupDir | Out-Null
        $ws = New-Object -ComObject WScript.Shell
        $sc = $ws.CreateShortcut($shortcutPath)
        $sc.TargetPath = $pythonw
        $sc.Arguments = "-m yggdrasil ui --no-browser"
        $sc.WorkingDirectory = $RepoRoot
        $sc.WindowStyle = 7
        $sc.Description = "Yggdrasil 后台静默定时采集（pythonw.exe 无黑框、不弹浏览器）"
        $sc.IconLocation = "$pythonw,0"
        $sc.Save()
        Write-Host "已创建开机自启快捷方式：$shortcutPath" -ForegroundColor Green
        Write-Host "当前开机自启状态：已开启" -ForegroundColor Green
    }

    Write-Host "快捷方式指向：pythonw.exe -m yggdrasil ui --no-browser（工作目录：$RepoRoot）"
    Write-Host "开机后纯静默跑在后台，不弹黑框也不弹浏览器；也可手动把该快捷方式拖进/拖出启动文件夹：$StartupDir"
    exit 0
}

try {
    switch ($Action) {
        "start" { Start-YggBackground }
        "stop" { Stop-YggBackground }
        "toggle-autostart" { Toggle-YggAutostart }
    }
} catch {
    Write-Host ("操作失败：" + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
