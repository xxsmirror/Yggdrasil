#Requires -Version 5.1
<#
.SYNOPSIS
    一键在 Windows 任务计划程序中注册/卸载 Yggdrasil 每日定时采集任务。

.DESCRIPTION
    默认每天 12:00 以当前用户身份（交互式登录令牌，无需保存密码）运行 run_daily_collect.ps1。
    使用当前用户会话可确保本地代理（如 127.0.0.1:7897）可用。支持 -WhatIf 预演。

.EXAMPLE
    # 注册默认每天 12:00 执行的任务
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_scheduled_task.ps1

.EXAMPLE
    # 自定义每天 08:30 执行，并顺带执行存储归档与 GC 维护
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_scheduled_task.ps1 -Time "08:30" -Maintenance

.EXAMPLE
    # 卸载定时任务
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_scheduled_task.ps1 -Uninstall
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$Time = "12:00",
    [string]$TaskName = "Yggdrasil-DailyCollect",
    [switch]$Maintenance,
    [switch]$Uninstall
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Stop"

# 卸载分支：任务不存在时友好提示并正常退出
if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        Write-Host "未找到任务 '$TaskName'，无需卸载。" -ForegroundColor Yellow
        exit 0
    }
    if ($PSCmdlet.ShouldProcess($TaskName, "Unregister-ScheduledTask")) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "已卸载定时任务：$TaskName" -ForegroundColor Green
    }
    exit 0
}

# 严格校验 24 小时制 HH:mm 时间格式（避免不同区域语言下字符串解析歧义）
if ($Time -notmatch '^([01]\d|2[0-3]):[0-5]\d$') {
    Write-Error "时间格式不正确：'$Time'，请使用 24 小时制 HH:mm（例如 12:00 或 08:30）。"
    exit 1
}
$parsedTime = [datetime]::ParseExact($Time, "HH:mm", [System.Globalization.CultureInfo]::InvariantCulture)

$CollectScript = Join-Path $PSScriptRoot "run_daily_collect.ps1"
if (-not (Test-Path -LiteralPath $CollectScript)) {
    Write-Error "找不到采集脚本：$CollectScript"
    exit 1
}
$RepoRoot = Split-Path $PSScriptRoot -Parent

# 使用 -WindowStyle Hidden 后台静默运行，绕过单机执行策略限制
$scriptArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$CollectScript`""
if ($Maintenance) { $scriptArgs += " -Maintenance" }

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $scriptArgs -WorkingDirectory $RepoRoot
$trigger = New-ScheduledTaskTrigger -Daily -At $parsedTime
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$description = "Yggdrasil 每日定时采集：schedule run --once + run --worker watch -c 4" + $(if ($Maintenance) { " + storage archive/gc" } else { "" }) + "（日志见 .ygg_data/logs/daily.log）"

if ($PSCmdlet.ShouldProcess($TaskName, "Register-ScheduledTask (Daily at $Time)")) {
    try {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description $description -Force | Out-Null
    } catch {
        Write-Error "注册任务计划失败：$($_.Exception.Message)。如权限不足，请以管理员身份运行 PowerShell 重试。"
        exit 1
    }
    Write-Host "成功注册定时任务：$TaskName（每天 $Time，Maintenance=$([bool]$Maintenance)）" -ForegroundColor Green
    Write-Host "运行脚本：$CollectScript"
    Write-Host "卸载命令：$PSCommandPath -Uninstall"
}
