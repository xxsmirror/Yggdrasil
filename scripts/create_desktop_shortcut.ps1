#Requires -Version 5.1
<#
.SYNOPSIS
    在 Windows 桌面一键创建 / 移除「Yggdrasil 控制台.lnk」快捷方式。

.DESCRIPTION
    使用 Windows WScript.Shell COM 创建快捷方式，指向 scripts/launch_ui.ps1。
    快捷方式以普通可见 PowerShell 窗口启动并保留窗口（-NoExit），便于查看本地访问地址、体检日志与缺包提示；
    双击桌面图标即可启动控制台并自动打开浏览器，关闭窗口或按 Ctrl+C 即可停止服务。

.EXAMPLE
    # 创建桌面快捷方式（支持 -WhatIf 预演，不写入桌面）
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create_desktop_shortcut.ps1

.EXAMPLE
    # 移除桌面快捷方式（同样支持 -WhatIf 与 -Remove）
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\create_desktop_shortcut.ps1 -Remove
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [switch]$Remove,
    [string]$DesktopDir,
    [string]$ShortcutName = "Yggdrasil 控制台.lnk"
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($DesktopDir)) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
}
if ([string]::IsNullOrWhiteSpace($DesktopDir)) {
    Write-Error "无法定位 Windows 桌面目录，可通过 -DesktopDir 显式指定。"
    exit 1
}

$LnkPath = Join-Path $DesktopDir $ShortcutName
$LaunchScript = Join-Path $PSScriptRoot "launch_ui.ps1"
$RepoRoot = Split-Path $PSScriptRoot -Parent

# 移除分支
if ($Remove) {
    if (-not (Test-Path -LiteralPath $LnkPath)) {
        Write-Host "桌面快捷方式不存在，无需移除：$LnkPath" -ForegroundColor Yellow
        exit 0
    }
    if ($PSCmdlet.ShouldProcess($LnkPath, "Remove-Item (remove desktop shortcut)")) {
        Remove-Item -LiteralPath $LnkPath -Force -Confirm:$false
        Write-Host "已移除桌面快捷方式：$LnkPath" -ForegroundColor Green
    }
    exit 0
}

if (-not (Test-Path -LiteralPath $LaunchScript)) {
    Write-Error "找不到启动脚本：$LaunchScript"
    exit 1
}

$TargetExe = Join-Path $PSHOME "powershell.exe"
$Arguments = "-NoProfile -NoExit -ExecutionPolicy Bypass -File `"$LaunchScript`""
$WorkingDirectory = $RepoRoot
$IconLocation = "$TargetExe,0"
$pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if ($pyCmd -and (Test-Path -LiteralPath $pyCmd.Source)) {
    $IconLocation = "$($pyCmd.Source),0"
}

Write-Host "快捷方式目标：$LnkPath"
Write-Host "  TargetPath       = $TargetExe"
Write-Host "  Arguments        = $Arguments"
Write-Host "  WorkingDirectory = $WorkingDirectory"

if ($PSCmdlet.ShouldProcess($LnkPath, "Create Yggdrasil desktop shortcut (WScript.Shell)")) {
    if (-not (Test-Path -LiteralPath $DesktopDir)) {
        New-Item -ItemType Directory -Path $DesktopDir -Force | Out-Null
    }
    $ws = $null
    $shortcut = $null
    try {
        $ws = New-Object -ComObject WScript.Shell
        $shortcut = $ws.CreateShortcut($LnkPath)
        $shortcut.TargetPath = $TargetExe
        $shortcut.Arguments = $Arguments
        $shortcut.WorkingDirectory = $WorkingDirectory
        $shortcut.WindowStyle = 1
        $shortcut.IconLocation = $IconLocation
        $shortcut.Description = "Yggdrasil 温润米纸本地控制台（ygg ui，默认 http://127.0.0.1:8765）"
        $shortcut.Save()
    } finally {
        if ($shortcut -ne $null) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shortcut) }
        if ($ws -ne $null) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($ws) }
        [GC]::Collect()
    }
    Write-Host "已成功创建桌面快捷方式：$LnkPath" -ForegroundColor Green
    Write-Host "双击即可启动控制台；如需删除：powershell -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Remove"
}
