#Requires -Version 5.1
<#
.SYNOPSIS
    万龙滑雪学校 PostgreSQL 数据库每日备份脚本（R-47）。
.DESCRIPTION
    1. 读取 D:\school\api\.env 中的 DATABASE_URL，使用 pg_dump -Fc 导出自定义格式归档到
       D:\backup\wanlong-YYYYMMDD-HHMMSS.dump。
    2. 校验退出码为 0 且输出文件非空后才落盘生效；绝不向日志输出数据库密码或密钥。
    3. 清理 D:\backup 下超过 7 天的每日备份（R-47）。
    4. 每周一额外复制一份到 D:\backup\weekly\，并清理超过 30 天的周备份（R-47）。
#>
[CmdletBinding()]
param(
    [string]$EnvFile = 'D:\school\api\.env',
    [string]$BackupDir = 'D:\backup',
    [string]$PgBinDir = 'C:\Program Files\PostgreSQL\16\bin',
    [int]$DailyRetentionDays = 7,
    [int]$WeeklyRetentionDays = 30,
    [string]$LogDir = 'D:\school\logs',
    [switch]$ForceWeekly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Read-DotEnvValue {
    param(
        [string]$Path,
        [string]$Key
    )
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "未找到环境配置文件：$Path"
    }
    foreach ($rawLine in Get-Content -LiteralPath $Path -Encoding UTF8) {
        $line = $rawLine.Trim()
        if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith('#')) {
            continue
        }
        $idx = $line.IndexOf('=')
        if ($idx -lt 1) {
            continue
        }
        $k = $line.Substring(0, $idx).Trim()
        if ($k -ceq $Key) {
            $v = $line.Substring($idx + 1).Trim()
            if (($v.StartsWith('"') -and $v.EndsWith('"')) -or ($v.StartsWith("'") -and $v.EndsWith("'"))) {
                $v = $v.Substring(1, $v.Length - 2)
            }
            return $v
        }
    }
    return $null
}

function Resolve-PgTool {
    param(
        [string]$ToolName,
        [string]$PreferredBinDir
    )
    if (-not [string]::IsNullOrWhiteSpace($PreferredBinDir)) {
        $candidate = Join-Path -Path $PreferredBinDir -ChildPath $ToolName
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }
    $cmd = Get-Command -Name $ToolName -ErrorAction SilentlyContinue
    if ($null -ne $cmd) {
        return $cmd.Source
    }
    throw "未找到 PostgreSQL 工具 '$ToolName'（已检查 $PreferredBinDir 与 PATH）。"
}

function Write-Log {
    param([string]$Message)
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $entry = "[$ts] [backup] $Message"
    Write-Host $entry
    if (-not [string]::IsNullOrWhiteSpace($script:LogFile)) {
        Add-Content -LiteralPath $script:LogFile -Value $entry -Encoding UTF8
    }
}

$weeklyDir = Join-Path -Path $BackupDir -ChildPath 'weekly'
foreach ($dir in @($BackupDir, $weeklyDir, $LogDir)) {
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
        New-Item -Path $dir -ItemType Directory -Force | Out-Null
    }
}
$script:LogFile = Join-Path -Path $LogDir -ChildPath 'backup.log'

$pgDumpExe = Resolve-PgTool -ToolName 'pg_dump.exe' -PreferredBinDir $PgBinDir

$dbUrl = Read-DotEnvValue -Path $EnvFile -Key 'DATABASE_URL'
if ([string]::IsNullOrWhiteSpace($dbUrl)) {
    throw "环境文件 $EnvFile 中缺少 DATABASE_URL。"
}
if ($dbUrl.StartsWith('postgresql+psycopg://')) {
    $dbUrl = 'postgresql://' + $dbUrl.Substring('postgresql+psycopg://'.Length)
}

$now = Get-Date
$stamp = $now.ToString('yyyyMMdd-HHmmss')
$finalFile = Join-Path -Path $BackupDir -ChildPath "wanlong-$stamp.dump"
$tmpFile = "$finalFile.tmp"

Write-Log "开始执行 PostgreSQL 自定义格式备份 -> $finalFile"
try {
    & $pgDumpExe '--format=custom' '--no-password' "--file=$tmpFile" $dbUrl
    if ($LASTEXITCODE -ne 0) {
        throw "pg_dump 失败，退出码：$LASTEXITCODE"
    }
    if (-not (Test-Path -LiteralPath $tmpFile -PathType Leaf)) {
        throw "pg_dump 未生成临时备份文件：$tmpFile"
    }
    $tmpInfo = Get-Item -LiteralPath $tmpFile
    if ($tmpInfo.Length -le 0) {
        throw "生成的备份文件大小为 0 字节：$tmpFile"
    }
    Move-Item -LiteralPath $tmpFile -Destination $finalFile -Force
} catch {
    if (Test-Path -LiteralPath $tmpFile -PathType Leaf) {
        Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
    }
    Write-Log "备份失败：$($_.Exception.Message)"
    throw
}

$finalInfo = Get-Item -LiteralPath $finalFile
$sizeMb = [Math]::Round($finalInfo.Length / 1MB, 2)
Write-Log "每日备份完成：$($finalInfo.Name)（$($finalInfo.Length) 字节，约 $sizeMb MB）"

# 周一归档到 D:\backup\weekly，并清理超过 30 天的周备份（R-47）
if ($ForceWeekly -or $now.DayOfWeek -eq [System.DayOfWeek]::Monday) {
    $weeklyTarget = Join-Path -Path $weeklyDir -ChildPath $finalInfo.Name
    Copy-Item -LiteralPath $finalFile -Destination $weeklyTarget -Force
    Write-Log "周一归档已写入：$weeklyTarget"

    $weeklyCutoff = $now.AddDays(-$WeeklyRetentionDays)
    $expiredWeekly = @(Get-ChildItem -LiteralPath $weeklyDir -Filter 'wanlong-*.dump' -File |
        Where-Object { $_.LastWriteTime -lt $weeklyCutoff -and $_.FullName -ne $weeklyTarget })
    foreach ($oldFile in $expiredWeekly) {
        Remove-Item -LiteralPath $oldFile.FullName -Force
        Write-Log "已清理过期周备份（>$WeeklyRetentionDays 天）：$($oldFile.Name)"
    }
}

# 清理超过 7 天的每日备份（R-47），绝不删除本次刚生成的备份
$dailyCutoff = $now.AddDays(-$DailyRetentionDays)
$expiredDaily = @(Get-ChildItem -LiteralPath $BackupDir -Filter 'wanlong-*.dump' -File |
    Where-Object { $_.LastWriteTime -lt $dailyCutoff -and $_.FullName -ne $finalFile })
foreach ($oldFile in $expiredDaily) {
    Remove-Item -LiteralPath $oldFile.FullName -Force
    Write-Log "已清理过期每日备份（>$DailyRetentionDays 天）：$($oldFile.Name)"
}

Write-Log "备份任务全部完成。"
