#Requires -Version 5.1
#Requires -RunAsAdministrator
<#
.SYNOPSIS
    注册万龙滑雪学校系统的 3 个 Windows 定时任务（不依赖桌面登录，重启自动生效）。
.DESCRIPTION
    严格遵循 T-23 #6、R-15、R-47：
    1. Wanlong-Transcode：每日 22:00 启动夜间转码 worker（--until 07:00，同时仅转 1 个，低于正常优先级）。
    2. Wanlong-Backup   ：每日 02:30 执行数据库备份（D:\backup 保留 7 天，周一归档至 D:\backup\weekly 保留 30 天）。
    3. Wanlong-Cleanup  ：每日 03:00 清理超过 48 小时的过期分片上传、残留原片与过期日志。
#>
[CmdletBinding()]
param(
    [string]$SchoolRoot = 'D:\school',
    [string]$TaskFolder = '\WanlongSchool\',
    [string]$RunAsUser = 'NT AUTHORITY\SYSTEM'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-Info {
    param([string]$Message)
    Write-Host "[install-tasks] $Message" -ForegroundColor Cyan
}

$apiDir = Join-Path $SchoolRoot 'api'
$pythonExe = Join-Path $SchoolRoot 'venv\Scripts\python.exe'
$scriptsDir = Join-Path $SchoolRoot 'scripts'
$logDir = Join-Path $SchoolRoot 'logs'
$backupScript = Join-Path $scriptsDir 'backup.ps1'
$cleanupScript = Join-Path $scriptsDir 'cleanup.ps1'

foreach ($requiredFile in @($pythonExe, $backupScript, $cleanupScript)) {
    if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "未找到必需文件：$requiredFile"
    }
}
if (-not (Test-Path -LiteralPath $logDir -PathType Container)) {
    New-Item -Path $logDir -ItemType Directory -Force | Out-Null
}

# 统一使用服务账号身份（无需交互式登录，重启服务器后无人登录桌面也可正常执行）
$logonType = if ($RunAsUser -ieq 'NT AUTHORITY\SYSTEM' -or $RunAsUser -ieq 'SYSTEM') {
    'ServiceAccount'
} else {
    'Password'
}
$principal = New-ScheduledTaskPrincipal -UserId $RunAsUser -LogonType $logonType -RunLevel Highest

# ========== 任务 1：22:00 夜间转码（--until 07:00，R-15） ==========
$transcodeLog = Join-Path $logDir 'transcode.log'
# 使用 PowerShell 包装设置 PYTHONPATH/PYTHONUTF8 并将输出追加到 transcode.log
$transcodeCmd = "`$env:PYTHONPATH = '$SchoolRoot;$apiDir'; `$env:PYTHONUTF8 = '1'; Set-Location -LiteralPath '$apiDir'; & '$pythonExe' -m worker.transcode --until 07:00 *>> '$transcodeLog'"
$transcodeAction = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command `"$transcodeCmd`"" `
    -WorkingDirectory $apiDir

$transcodeTrigger = New-ScheduledTaskTrigger -Daily -At '22:00'
# 12 小时执行上限，确保 07:00 前领到的最后一个任务能完整转完而不被强杀（R-15）
$transcodeSettings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 12) `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

Write-Info "注册定时任务：${TaskFolder}Wanlong-Transcode（每日 22:00）"
Register-ScheduledTask `
    -TaskPath $TaskFolder `
    -TaskName 'Wanlong-Transcode' `
    -Description '万龙滑雪学校夜间视频转码任务（22:00 开始，07:00 后不领新任务，R-15）' `
    -Action $transcodeAction `
    -Trigger $transcodeTrigger `
    -Principal $principal `
    -Settings $transcodeSettings `
    -Force | Out-Null

# ========== 任务 2：02:30 数据库每日备份（R-47） ==========
$backupAction = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$backupScript`"" `
    -WorkingDirectory $scriptsDir

$backupTrigger = New-ScheduledTaskTrigger -Daily -At '02:30'
$backupSettings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

Write-Info "注册定时任务：${TaskFolder}Wanlong-Backup（每日 02:30）"
Register-ScheduledTask `
    -TaskPath $TaskFolder `
    -TaskName 'Wanlong-Backup' `
    -Description '万龙滑雪学校 PostgreSQL 每日备份与周一归档（R-47）' `
    -Action $backupAction `
    -Trigger $backupTrigger `
    -Principal $principal `
    -Settings $backupSettings `
    -Force | Out-Null

# ========== 任务 3：03:00 清理过期上传与残留原片 ==========
$cleanupAction = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$cleanupScript`"" `
    -WorkingDirectory $scriptsDir

$cleanupTrigger = New-ScheduledTaskTrigger -Daily -At '03:00'
$cleanupSettings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

Write-Info "注册定时任务：${TaskFolder}Wanlong-Cleanup（每日 03:00）"
Register-ScheduledTask `
    -TaskPath $TaskFolder `
    -TaskName 'Wanlong-Cleanup' `
    -Description '万龙滑雪学校清理过期上传（48h）、残留原片与旧日志' `
    -Action $cleanupAction `
    -Trigger $cleanupTrigger `
    -Principal $principal `
    -Settings $cleanupSettings `
    -Force | Out-Null

Write-Info "定时任务注册完成，当前状态："
Get-ScheduledTask -TaskPath $TaskFolder | ForEach-Object {
    $info = Get-ScheduledTaskInfo -TaskName $_.TaskName -TaskPath $_.TaskPath
    [PSCustomObject]@{
        TaskName    = $_.TaskName
        State       = $_.State
        NextRunTime = $info.NextRunTime
    }
} | Format-Table -AutoSize
