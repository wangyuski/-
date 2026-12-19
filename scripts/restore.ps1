#Requires -Version 5.1
<#
.SYNOPSIS
    从 pg_dump 自定义格式备份恢复数据库，并逐表核对全部 20 张业务表行数。
.DESCRIPTION
    1. 支持 -Latest（自动选取 D:\backup 下最新的 *.dump）或 -DumpFile <路径>。
    2. 遵循安全规范（AGENTS.md #5）：
       - 严禁未经确认覆盖正式库；若 -TargetDb 等于正式库名，必须同时传入 -ForceOverwriteProd
         并完成交互式二次输入确认。
       - 若目标库已存在且未传 -RecreateTarget，则拒绝覆盖并提示。
    3. 自动创建不存在的目标库，使用 pg_restore --no-owner --no-privileges 恢复数据。
    4. 逐一比对源库与恢复库的全部 20 张业务表行数，输出逐表 PASS/FAIL 报告。
.EXAMPLE
    D:\school\scripts\restore.ps1 -Latest -TargetDb wanlong_restore_check
.EXAMPLE
    D:\school\scripts\restore.ps1 -DumpFile D:\backup\wanlong-20261219-023000.dump -TargetDb wanlong_restore_check -PgAdminUser postgres
#>
[CmdletBinding(DefaultParameterSetName = 'ByLatest')]
param(
    [Parameter(ParameterSetName = 'ByLatest', Mandatory = $true)]
    [switch]$Latest,

    [Parameter(ParameterSetName = 'ByFile', Mandatory = $true)]
    [string]$DumpFile,

    [Parameter(Mandatory = $true)]
    [string]$TargetDb,

    [string]$SourceDb = '',
    [string]$EnvFile = 'D:\school\api\.env',
    [string]$BackupDir = 'D:\backup',
    [string]$PgBinDir = 'C:\Program Files\PostgreSQL\16\bin',
    [string]$PgHost = '127.0.0.1',
    [int]$PgPort = 5432,
    [string]$PgAdminUser = 'postgres',
    [string]$RestoreRole = '',
    [switch]$RecreateTarget,
    [switch]$ForceOverwriteProd,
    [switch]$SkipRowCountCompare
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# data-model.sql 定义的全部 20 张业务表（顺序与 api/app/models.py ALL_BUSINESS_TABLES 一致）
$BusinessTables = @(
    'coaches',
    'admin_users',
    'sessions',
    'login_attempts',
    'app_settings',
    'courses',
    'course_targets',
    'course_categories',
    'materials',
    'uploads',
    'transcode_jobs',
    'coach_courses',
    'progress',
    'questions',
    'exams',
    'exam_items',
    'exam_events',
    'relearn_tasks',
    'import_batches',
    'audit_logs'
)

function Write-Info {
    param([string]$Message)
    Write-Host "[restore] $Message" -ForegroundColor Cyan
}

function Read-DotEnvValue {
    param(
        [string]$Path,
        [string]$Key
    )
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $null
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

function Parse-DbNameFromUrl {
    param([string]$Url)
    if ([string]::IsNullOrWhiteSpace($Url)) {
        return $null
    }
    $normalized = $Url
    if ($normalized.StartsWith('postgresql+psycopg://')) {
        $normalized = 'postgresql://' + $normalized.Substring('postgresql+psycopg://'.Length)
    }
    try {
        $uri = [System.Uri]$normalized
        $db = $uri.AbsolutePath.Trim('/')
        if (-not [string]::IsNullOrWhiteSpace($db)) {
            return $db
        }
    } catch {
        # 回退解析
    }
    return $null
}

# 1. 校验目标库名与角色名合法性（仅允许小写字母、数字与下划线，防止 SQL 注入与大小写错配）
if ($TargetDb -cnotmatch '^[a-z_][a-z0-9_]*$') {
    throw "目标库名非法（仅允许小写字母、数字与下划线，且不能以数字开头）：$TargetDb"
}
if ($TargetDb -in @('postgres', 'template0', 'template1')) {
    throw "安全限制：禁止向系统数据库 '$TargetDb' 执行恢复操作。"
}

if (-not [string]::IsNullOrWhiteSpace($RestoreRole) -and $RestoreRole -cnotmatch '^[a-z_][a-z0-9_]*$') {
    throw "恢复属主角色名非法（仅允许小写字母、数字与下划线，且不能以数字开头）：$RestoreRole"
}

# 2. 解析正式库名与连接参数
$envDbUrl = Read-DotEnvValue -Path $EnvFile -Key 'DATABASE_URL'
if (-not [string]::IsNullOrWhiteSpace($envDbUrl) -and $envDbUrl.StartsWith('postgresql+psycopg://')) {
    $envDbUrl = 'postgresql://' + $envDbUrl.Substring('postgresql+psycopg://'.Length)
}
$prodDbName = Parse-DbNameFromUrl -Url $envDbUrl
if ([string]::IsNullOrWhiteSpace($SourceDb)) {
    $SourceDb = if (-not [string]::IsNullOrWhiteSpace($prodDbName)) { $prodDbName } else { 'wanlong' }
}

# 3. 正式库覆盖保护（AGENTS.md #5）
if ($TargetDb -ieq $SourceDb -or (-not [string]::IsNullOrWhiteSpace($prodDbName) -and $TargetDb -ieq $prodDbName)) {
    if (-not $ForceOverwriteProd) {
        throw "安全限制：目标库 '$TargetDb' 与正式库同名。演练恢复请指定其他库名（如 -TargetDb wanlong_restore_check）；若确需覆盖正式库，必须显式传入 -ForceOverwriteProd 并完成人工确认。"
    }
    Write-Warning "警告：您即将覆盖正式数据库 '$TargetDb'！操作前请确保已停止 WanlongApi 服务并完成最新备份。"
    $confirmToken = "YES-OVERWRITE-$TargetDb"
    $userInput = Read-Host "请输入 '$confirmToken' 确认覆盖正式库（输入其他内容将取消）"
    if ($userInput -cne $confirmToken) {
        throw "未通过人工确认，已安全中止对正式库 '$TargetDb' 的覆盖操作。"
    }
    $RecreateTarget = $true
}

# 4. 确定备份文件
$resolvedDump = $null
if ($Latest) {
    if (-not (Test-Path -LiteralPath $BackupDir -PathType Container)) {
        throw "备份目录不存在：$BackupDir"
    }
    $newest = Get-ChildItem -LiteralPath $BackupDir -Filter '*.dump' -File |
        Sort-Object -Property LastWriteTime -Descending |
        Select-Object -First 1
    if ($null -eq $newest) {
        throw "在 $BackupDir 中未找到任何 *.dump 备份文件。"
    }
    $resolvedDump = $newest.FullName
} else {
    if (-not (Test-Path -LiteralPath $DumpFile -PathType Leaf)) {
        throw "指定的备份文件不存在：$DumpFile"
    }
    $resolvedDump = (Resolve-Path -LiteralPath $DumpFile).Path
}

$dumpInfo = Get-Item -LiteralPath $resolvedDump
if ($dumpInfo.Length -le 0) {
    throw "备份文件为空（0 字节）：$resolvedDump"
}
Write-Info "选用备份文件：$resolvedDump（$($dumpInfo.Length) 字节）"

# 5. 定位 psql 与 pg_restore
$psqlExe = Resolve-PgTool -ToolName 'psql.exe' -PreferredBinDir $PgBinDir
$pgRestoreExe = Resolve-PgTool -ToolName 'pg_restore.exe' -PreferredBinDir $PgBinDir

$commonPgArgs = @('-h', $PgHost, '-p', "$PgPort", '-U', $PgAdminUser, '-w')

# 6. 检查目标库是否存在，按需创建或重建（所有 SQL 均经 stdin -f - 传入 psql，规避 PS 5.1 参数双引号剥离）
Write-Info "检查目标数据库 '$TargetDb' 状态（使用管理账号 $PgAdminUser@$PgHost`:$PgPort）..."
$existsSql = "SELECT 1 FROM pg_database WHERE datname = '$TargetDb';"
$existsRaw = $existsSql | & $psqlExe @commonPgArgs -d 'postgres' -t -A -v 'ON_ERROR_STOP=1' -f '-'
if ($LASTEXITCODE -ne 0) {
    throw "连接 PostgreSQL 失败（退出码 $LASTEXITCODE）。请确认 PostgreSQL 正在运行，且已为 '$PgAdminUser' 配置 pgpass.conf 或 PGPASSWORD 环境变量。"
}
$dbExists = ($existsRaw -join '').Trim() -eq '1'

if ($dbExists) {
    if (-not $RecreateTarget) {
        throw "目标数据库 '$TargetDb' 已存在。为防误删数据，请先人工确认并删除该库，或使用 -RecreateTarget 参数重建后再恢复。"
    }
    Write-Info "重建已存在的目标数据库 '$TargetDb'..."
    $terminateSql = "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$TargetDb' AND pid <> pg_backend_pid();"
    $terminateSql | & $psqlExe @commonPgArgs -d 'postgres' -v 'ON_ERROR_STOP=1' -f '-' | Out-Null
    $dropSql = "DROP DATABASE `"$TargetDb`";"
    $dropSql | & $psqlExe @commonPgArgs -d 'postgres' -v 'ON_ERROR_STOP=1' -f '-'
    if ($LASTEXITCODE -ne 0) {
        throw "删除已有目标数据库 '$TargetDb' 失败（退出码 $LASTEXITCODE）。"
    }
    $dbExists = $false
}

if (-not $dbExists) {
    $ownerClause = if (-not [string]::IsNullOrWhiteSpace($RestoreRole)) {
        " OWNER `"$RestoreRole`""
    } else {
        ''
    }
    Write-Info "创建目标数据库 '$TargetDb'（UTF8$ownerClause）..."
    $createSql = "CREATE DATABASE `"$TargetDb`" WITH$ownerClause ENCODING = 'UTF8';"
    $createSql | & $psqlExe @commonPgArgs -d 'postgres' -v 'ON_ERROR_STOP=1' -f '-'
    if ($LASTEXITCODE -ne 0) {
        throw "创建目标数据库 '$TargetDb' 失败（退出码 $LASTEXITCODE）。"
    }
    if (-not [string]::IsNullOrWhiteSpace($RestoreRole)) {
        $grantSql = "GRANT ALL ON SCHEMA public TO `"$RestoreRole`";"
        $grantSql | & $psqlExe @commonPgArgs -d $TargetDb -v 'ON_ERROR_STOP=1' -f '-'
        if ($LASTEXITCODE -ne 0) {
            throw "授予角色 '$RestoreRole' public schema 权限失败（退出码 $LASTEXITCODE）。"
        }
    }
}

# 7. 执行 pg_restore
Write-Info "正在向 '$TargetDb' 执行 pg_restore ..."
$restoreArgs = @($commonPgArgs + @('--no-owner', '--no-privileges', '--exit-on-error'))
if (-not [string]::IsNullOrWhiteSpace($RestoreRole)) {
    $restoreArgs += "--role=$RestoreRole"
}
$restoreArgs += @('-d', $TargetDb, $resolvedDump)
& $pgRestoreExe @restoreArgs
if ($LASTEXITCODE -ne 0) {
    throw "pg_restore 执行失败（退出码 $LASTEXITCODE）。"
}
Write-Info "pg_restore 恢复完成。"

# 8. 核对全部 20 张业务表行数
function Get-TableRowCounts {
    param(
        [string]$DatabaseName,
        [string[]]$Tables
    )
    $selects = $Tables | ForEach-Object {
        "SELECT '$_' AS table_name, COUNT(*)::bigint AS row_count FROM `"$_`""
    }
    $sql = ($selects -join " UNION ALL ") + " ORDER BY table_name;"
    $lines = $sql | & $psqlExe @commonPgArgs -d $DatabaseName -t -A -F '|' -v 'ON_ERROR_STOP=1' -f '-'
    if ($LASTEXITCODE -ne 0) {
        throw "查询数据库 '$DatabaseName' 各表行数失败（退出码 $LASTEXITCODE）。"
    }
    $map = @{}
    foreach ($line in $lines) {
        $trimmed = $line.Trim()
        if ([string]::IsNullOrWhiteSpace($trimmed)) {
            continue
        }
        $parts = $trimmed.Split('|')
        if ($parts.Count -eq 2) {
            $map[$parts[0]] = [int64]$parts[1]
        }
    }
    return $map
}

if ($SkipRowCountCompare) {
    Write-Info "已指定 -SkipRowCountCompare，仅校验目标库 '$TargetDb' 全部 20 张业务表可查询..."
    $targetCounts = Get-TableRowCounts -DatabaseName $TargetDb -Tables $BusinessTables
    $rows = foreach ($tbl in $BusinessTables) {
        [PSCustomObject]@{
            Table        = $tbl
            RestoredRows = if ($targetCounts.ContainsKey($tbl)) { $targetCounts[$tbl] } else { -1 }
            Status       = if ($targetCounts.ContainsKey($tbl)) { 'OK' } else { 'MISSING' }
        }
    }
    $rows | Format-Table -AutoSize
    if (@($rows | Where-Object { $_.Status -ne 'OK' }).Count -gt 0) {
        throw "RESTORE_VERIFY_FAIL：目标库缺少部分业务表。"
    }
    Write-Host "RESTORE_VERIFY_PASS（仅校验恢复库结构与行数，$($BusinessTables.Count)/$($BusinessTables.Count) 张表正常）" -ForegroundColor Green
    exit 0
}

Write-Info "比对源库 '$SourceDb' 与恢复库 '$TargetDb' 全部 $($BusinessTables.Count) 张业务表行数..."
$sourceCounts = Get-TableRowCounts -DatabaseName $SourceDb -Tables $BusinessTables
$targetCounts = Get-TableRowCounts -DatabaseName $TargetDb -Tables $BusinessTables

$mismatches = 0
$report = foreach ($tbl in $BusinessTables) {
    $srcVal = if ($sourceCounts.ContainsKey($tbl)) { $sourceCounts[$tbl] } else { -1 }
    $dstVal = if ($targetCounts.ContainsKey($tbl)) { $targetCounts[$tbl] } else { -1 }
    $ok = ($srcVal -ge 0) -and ($srcVal -eq $dstVal)
    if (-not $ok) {
        $mismatches++
    }
    [PSCustomObject]@{
        Table        = $tbl
        SourceRows   = $srcVal
        RestoredRows = $dstVal
        Status       = if ($ok) { 'PASS' } else { 'FAIL' }
    }
}

$report | Format-Table -AutoSize

if ($mismatches -gt 0) {
    Write-Error "RESTORE_VERIFY_FAIL：共有 $mismatches 张表行数不一致！"
    exit 1
}

Write-Host "RESTORE_VERIFY_PASS（$($BusinessTables.Count)/$($BusinessTables.Count) 张业务表行数完全一致）" -ForegroundColor Green
if ($TargetDb -ine $SourceDb) {
    Write-Info "提示：演练核对完成后，可按需手动清理临时演练库（例如 DROP DATABASE $TargetDb;）。"
}
