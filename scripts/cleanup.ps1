#Requires -Version 5.1
<#
.SYNOPSIS
    万龙滑雪学校每日定时清理脚本（过期上传、残留原片与旧日志）。
.DESCRIPTION
    由定时任务每日 03:00 执行（T-23 #6）：
    1. 调用 `python -m app.services.uploads cleanup` 标记并清理超过 48 小时的未完成分片上传。
    2. 扫描 D:\upload\originals 下已无任何 materials.source_path 引用的残留原片（例如发布成功
       后因文件锁导致事后删除失败的原片，R-16），并跳过近期修改文件以防误删正在合并的上传。
    3. 清理 D:\school\logs 下超过保留天数的历史轮转日志。
#>
[CmdletBinding()]
param(
    [string]$SchoolRoot = 'D:\school',
    [int]$OrphanMinAgeHours = 2,
    [int]$LogRetentionDays = 30
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$apiDir = Join-Path -Path $SchoolRoot -ChildPath 'api'
$pythonExe = Join-Path -Path $SchoolRoot -ChildPath 'venv\Scripts\python.exe'
$logDir = Join-Path -Path $SchoolRoot -ChildPath 'logs'

if (-not (Test-Path -LiteralPath $logDir -PathType Container)) {
    New-Item -Path $logDir -ItemType Directory -Force | Out-Null
}
$script:LogFile = Join-Path -Path $logDir -ChildPath 'cleanup.log'

function Write-Log {
    param([string]$Message)
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $entry = "[$ts] [cleanup] $Message"
    Write-Host $entry
    Add-Content -LiteralPath $script:LogFile -Value $entry -Encoding UTF8
}

if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
    throw "未找到 Python 解释器：$pythonExe"
}

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONPATH = "$SchoolRoot;$apiDir"

Push-Location -LiteralPath $apiDir
try {
    # 1. 清理 48 小时过期分片上传与孤儿暂存目录
    # Windows PowerShell 5.1 中 $ErrorActionPreference='Stop' 与 2>&1 组合会把原生进程 stderr
    # 误判为终止性异常，因此临时切换为 Continue 并严格以 $LASTEXITCODE 判断成败。
    Write-Log "开始执行过期分片上传清理（python -m app.services.uploads cleanup）..."
    $uploadOutput = @()
    $uploadExit = 0
    try {
        $ErrorActionPreference = 'Continue'
        $uploadOutput = @(& $pythonExe -m app.services.uploads cleanup 2>&1)
        $uploadExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = 'Stop'
    }
    foreach ($line in $uploadOutput) {
        Write-Log "  [uploads] $($line.ToString())"
    }
    if ($uploadExit -ne 0) {
        throw "过期上传清理失败（退出码 $uploadExit）"
    }

    # 2. 清理已发布但事后删盘失败的残留原片（R-16）
    Write-Log "开始扫描并清理残留原片（最小文件年龄：$OrphanMinAgeHours 小时）..."
    $orphanCleanupCode = @'
import sys
import time
from pathlib import Path
from sqlalchemy import select
from app.config import load_settings
from app.db import create_db_engine, create_session_factory
from app.models import Material
from app.services.uploads import resolve_source_path

min_age_hours = float(sys.argv[1]) if len(sys.argv) > 1 else 2.0
settings = load_settings()
originals_root = settings.upload_dir / "originals"

if not originals_root.is_dir():
    print("orphan_originals_removed=0 freed_bytes=0 skipped_missing_dir=1")
    sys.exit(0)

engine = create_db_engine(settings.sqlalchemy_database_url)
try:
    session_factory = create_session_factory(engine)
    with session_factory() as db:
        rows = db.scalars(
            select(Material.source_path).where(Material.source_path.is_not(None))
        ).all()
finally:
    engine.dispose()

active_paths = set()
for raw in rows:
    if not raw:
        continue
    try:
        active_paths.add(resolve_source_path(settings.upload_dir, raw).resolve())
    except OSError:
        continue

cutoff_ts = time.time() - (min_age_hours * 3600.0)
removed = 0
freed_bytes = 0
failed = 0

for file_path in list(originals_root.rglob("*")):
    if not file_path.is_file():
        continue
    try:
        resolved = file_path.resolve()
        stat = file_path.stat()
    except OSError:
        continue

    if resolved in active_paths:
        continue
    if stat.st_mtime >= cutoff_ts:
        continue

    try:
        size = stat.st_size
        file_path.unlink()
        removed += 1
        freed_bytes += size
    except OSError as exc:
        failed += 1
        print(f"warn_unlink_failed={file_path} err={exc}", file=sys.stderr)

# 清理 originals 下已空的子目录（不删除 originals 根目录本身）
for sub in sorted(originals_root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
    if sub.is_dir():
        try:
            next(sub.iterdir())
        except StopIteration:
            try:
                sub.rmdir()
            except OSError:
                pass
        except OSError:
            pass

print(f"orphan_originals_removed={removed} freed_bytes={freed_bytes} failed={failed}")
'@

    $orphanOutput = @()
    $orphanExit = 0
    try {
        $ErrorActionPreference = 'Continue'
        $orphanOutput = @($orphanCleanupCode | & $pythonExe - "$OrphanMinAgeHours" 2>&1)
        $orphanExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = 'Stop'
    }
    foreach ($line in $orphanOutput) {
        Write-Log "  [originals] $($line.ToString())"
    }
    if ($orphanExit -ne 0) {
        throw "残留原片清理失败（退出码 $orphanExit）"
    }
} finally {
    Pop-Location
}

# 3. 清理过期日志（保留当前活动主日志文件，仅删除历史轮转与旧 IIS 日志）
Write-Log "开始清理超过 $LogRetentionDays 天的历史日志..."
$logCutoff = (Get-Date).AddDays(-$LogRetentionDays)
$activeLogNames = @('api-stdout.log', 'api-stderr.log', 'backup.log', 'cleanup.log', 'transcode.log', 'deploy.log')
$purgedLogs = 0

$oldLogs = @(Get-ChildItem -LiteralPath $logDir -Recurse -File -Include '*.log', '*.txt' |
    Where-Object {
        $_.LastWriteTime -lt $logCutoff -and
        -not ($_.DirectoryName -ieq $logDir -and $activeLogNames -contains $_.Name)
    })
foreach ($lf in $oldLogs) {
    try {
        Remove-Item -LiteralPath $lf.FullName -Force
        $purgedLogs++
    } catch {
        Write-Log "跳过无法删除的日志文件：$($lf.FullName)（$($_.Exception.Message)）"
    }
}
Write-Log "日志清理完成：共删除 $purgedLogs 个历史日志文件。"
Write-Log "每日清理任务全部完成。"
