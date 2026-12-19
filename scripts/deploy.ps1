#Requires -Version 5.1
#Requires -RunAsAdministrator
<#
.SYNOPSIS
    万龙滑雪学校离线发布与自动回退脚本（绝不在服务器安装或运行 Node）。
.DESCRIPTION
    严格遵循 T-23 #2：先备份 -> 保存快照 -> 停服 -> 更新文件与离线依赖 -> 迁移数据库 -> 启服验活；
    任意步骤失败时自动回退程序与前端静态文件并重启旧版服务，同时打印数据库回退指引。
.PARAMETER ReleaseDir
    在开发机构建并拷贝到服务器的发布包根目录，必须包含：
    - api\app\main.py（及 api\requirements.txt）
    - worker\transcode.py
    - db\migrations\
    - web\dist\index.html 与 web\dist\admin\index.html（开发机预构建产物）
    - 可选：packages\（离线 Python wheel 包）与 scripts\
.EXAMPLE
    D:\school\scripts\deploy.ps1 -ReleaseDir D:\release\20261219
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ReleaseDir,

    [string]$SchoolRoot = 'D:\school',
    [string]$ServiceName = 'WanlongApi',
    [string]$HealthUrl = 'http://127.0.0.1:8080/api/health',
    [string]$BackupDir = 'D:\backup',
    [switch]$SkipWheelInstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$apiDir = Join-Path $SchoolRoot 'api'
$workerDir = Join-Path $SchoolRoot 'worker'
$dbDir = Join-Path $SchoolRoot 'db'
$webDir = Join-Path $SchoolRoot 'web'
$scriptsDir = Join-Path $SchoolRoot 'scripts'
$logDir = Join-Path $SchoolRoot 'logs'
$packagesDir = Join-Path $SchoolRoot 'packages'
$rollbackRoot = Join-Path $SchoolRoot 'rollback'

$pythonExe = Join-Path $SchoolRoot 'venv\Scripts\python.exe'
$pipExe = Join-Path $SchoolRoot 'venv\Scripts\pip.exe'
$envFile = Join-Path $apiDir '.env'
$backupScript = Join-Path $scriptsDir 'backup.ps1'

if (-not (Test-Path -LiteralPath $logDir -PathType Container)) {
    New-Item -Path $logDir -ItemType Directory -Force | Out-Null
}
$script:LogFile = Join-Path $logDir 'deploy.log'

function Write-Log {
    param([string]$Message)
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $entry = "[$ts] [deploy] $Message"
    Write-Host $entry
    Add-Content -LiteralPath $script:LogFile -Value $entry -Encoding UTF8
}

function Invoke-RobocopyMirror {
    param(
        [string]$Source,
        [string]$Destination,
        [string[]]$ExcludeFiles = @(),
        [string[]]$ExcludeDirs = @('__pycache__', '.pytest_cache')
    )
    if (-not (Test-Path -LiteralPath $Destination -PathType Container)) {
        New-Item -Path $Destination -ItemType Directory -Force | Out-Null
    }
    $args = @($Source, $Destination, '/MIR', '/NFL', '/NDL', '/NJH', '/NJS', '/NP', '/R:3', '/W:2')
    if ($ExcludeFiles.Count -gt 0) {
        $args += '/XF'
        $args += $ExcludeFiles
    }
    if ($ExcludeDirs.Count -gt 0) {
        $args += '/XD'
        $args += $ExcludeDirs
    }
    & robocopy.exe @args | Out-Null
    # Robocopy 退出码 0..7 表示成功（>=8 表示存在错误）
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy 同步失败（$Source -> $Destination，退出码 $LASTEXITCODE）"
    }
}

function Wait-HealthCheck {
    param(
        [string]$Url,
        [int]$TimeoutSeconds = 30
    )
    for ($i = 0; $i -lt $TimeoutSeconds; $i++) {
        Start-Sleep -Seconds 1
        try {
            $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
            if ($resp.StatusCode -eq 200) {
                return $resp.Content
            }
        } catch {
            # 等待服务启动
        }
    }
    return $null
}

# ========== 发布前预检 ==========
$ReleaseDir = (Resolve-Path -LiteralPath $ReleaseDir).Path
Write-Log "开始发布预检，发布包目录：$ReleaseDir"

$releaseApi = Join-Path $ReleaseDir 'api'
$releaseWorker = Join-Path $ReleaseDir 'worker'
$releaseDb = Join-Path $ReleaseDir 'db'
$releaseWebDist = Join-Path $ReleaseDir 'web\dist'
$releaseScripts = Join-Path $ReleaseDir 'scripts'
$releasePackages = Join-Path $ReleaseDir 'packages'

$requiredChecks = @(
    (Join-Path $releaseApi 'app\main.py'),
    (Join-Path $releaseApi 'requirements.txt'),
    (Join-Path $releaseWorker 'transcode.py'),
    (Join-Path $releaseDb 'migrations'),
    (Join-Path $releaseWebDist 'index.html'),
    (Join-Path $releaseWebDist 'admin\index.html'),
    $pythonExe,
    $envFile,
    $backupScript
)
foreach ($req in $requiredChecks) {
    if (-not (Test-Path -LiteralPath $req)) {
        throw "发布预检失败，缺少必需文件或目录：$req"
    }
}

$activeFfmpeg = Get-Process -Name 'ffmpeg' -ErrorAction SilentlyContinue
if ($null -ne $activeFfmpeg) {
    Write-Warning "检测到 ffmpeg.exe 正在运行（夜间转码进行中），建议避开转码窗口或确认无影响后再发布。"
}

# ========== 第 1 步：发布前强制执行数据库备份 ==========
Write-Log "第 1 步：执行发布前数据库备份..."
& powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $backupScript -EnvFile $envFile -BackupDir $BackupDir -LogDir $logDir
if ($LASTEXITCODE -ne 0) {
    throw "发布前数据库备份失败（退出码 $LASTEXITCODE），已中止发布，未做任何变更。"
}
$preDeployDump = Get-ChildItem -LiteralPath $BackupDir -Filter 'wanlong-*.dump' -File |
    Sort-Object -Property LastWriteTime -Descending |
    Select-Object -First 1
Write-Log "发布前备份文件已就绪：$($preDeployDump.FullName)"

# ========== 第 2 步：保存当前版本回退快照（不含 .env） ==========
$stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
$snapshotDir = Join-Path $rollbackRoot $stamp
Write-Log "第 2 步：保存当前运行版本回退快照 -> $snapshotDir"
New-Item -Path $snapshotDir -ItemType Directory -Force | Out-Null

if (Test-Path -LiteralPath $apiDir -PathType Container) {
    Invoke-RobocopyMirror -Source $apiDir -Destination (Join-Path $snapshotDir 'api') -ExcludeFiles @('.env')
}
if (Test-Path -LiteralPath $workerDir -PathType Container) {
    Invoke-RobocopyMirror -Source $workerDir -Destination (Join-Path $snapshotDir 'worker')
}
if (Test-Path -LiteralPath $dbDir -PathType Container) {
    Invoke-RobocopyMirror -Source $dbDir -Destination (Join-Path $snapshotDir 'db')
}
if (Test-Path -LiteralPath $webDir -PathType Container) {
    Invoke-RobocopyMirror -Source $webDir -Destination (Join-Path $snapshotDir 'web')
}

$migrationExecuted = $false

try {
    # ========== 第 3 步：停止 API 服务 ==========
    $svc = Get-Service -Name $ServiceName -ErrorAction Stop
    if ($svc.Status -ne 'Stopped') {
        Write-Log "第 3 步：停止服务 $ServiceName ..."
        Stop-Service -Name $ServiceName -Force
        $svc.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30))
    } else {
        Write-Log "第 3 步：服务 $ServiceName 已处于停止状态。"
    }

    # ========== 第 4 步：更新后端、Worker、迁移脚本、前端预构建产物与运维脚本 ==========
    Write-Log "第 4 步：同步代码与预构建前端（严格保留 $envFile）..."
    Invoke-RobocopyMirror -Source $releaseApi -Destination $apiDir -ExcludeFiles @('.env')
    Invoke-RobocopyMirror -Source $releaseWorker -Destination $workerDir
    Invoke-RobocopyMirror -Source $releaseDb -Destination $dbDir

    # 同步预构建前端静态文件到 D:\school\web，并部署 IIS web.config
    Invoke-RobocopyMirror -Source $releaseWebDist -Destination $webDir -ExcludeFiles @('web.config')

    $webConfigSrc = Join-Path $releaseScripts 'iis-web.config'
    if (-not (Test-Path -LiteralPath $webConfigSrc -PathType Leaf)) {
        $webConfigSrc = Join-Path $scriptsDir 'iis-web.config'
    }
    if (Test-Path -LiteralPath $webConfigSrc -PathType Leaf) {
        Copy-Item -LiteralPath $webConfigSrc -Destination (Join-Path $webDir 'web.config') -Force
    }

    # 若发布包内包含新版 scripts，同步更新 scripts\ 中的 .ps1 与 iis-web.config（不删 nssm.exe）
    if (Test-Path -LiteralPath $releaseScripts -PathType Container) {
        Get-ChildItem -LiteralPath $releaseScripts -File | Where-Object {
            $_.Extension -in @('.ps1', '.config')
        } | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $scriptsDir $_.Name) -Force
        }
    }

    # 离线同步并安装 Python wheels（若发布包携带 packages\）
    if (-not $SkipWheelInstall) {
        $wheelSource = $null
        if ((Test-Path -LiteralPath $releasePackages -PathType Container) -and
            (@(Get-ChildItem -LiteralPath $releasePackages -Filter '*.whl' -File).Count -gt 0)) {
            Invoke-RobocopyMirror -Source $releasePackages -Destination $packagesDir
            $wheelSource = $packagesDir
        } elseif ((Test-Path -LiteralPath $packagesDir -PathType Container) -and
            (@(Get-ChildItem -LiteralPath $packagesDir -Filter '*.whl' -File).Count -gt 0)) {
            $wheelSource = $packagesDir
        }

        if ($null -ne $wheelSource) {
            Write-Log "从离线目录 $wheelSource 校验/安装 Python 依赖..."
            & $pipExe install '--no-index' '--find-links' $wheelSource '-r' (Join-Path $apiDir 'requirements.txt')
            if ($LASTEXITCODE -ne 0) {
                throw "离线安装 Python 依赖失败（退出码 $LASTEXITCODE）"
            }
        } else {
            Write-Log "未检测到离线 wheel 目录，跳过 pip 安装。"
        }
    }

    # ========== 第 5 步：执行数据库迁移 ==========
    Write-Log "第 5 步：执行数据库迁移（python -m app.migrate）..."
    $env:PYTHONUTF8 = '1'
    $env:PYTHONPATH = "$SchoolRoot;$apiDir"
    Push-Location -LiteralPath $apiDir
    try {
        & $pythonExe -m app.migrate
        if ($LASTEXITCODE -ne 0) {
            throw "数据库迁移失败（退出码 $LASTEXITCODE）"
        }
        $migrationExecuted = $true
    } finally {
        Pop-Location
    }

    # ========== 第 6 步：启动 API 服务并验证健康检查与 SPA 入口 ==========
    Write-Log "第 6 步：启动服务 $ServiceName 并验证 $HealthUrl ..."
    Start-Service -Name $ServiceName
    $healthBody = Wait-HealthCheck -Url $HealthUrl -TimeoutSeconds 30
    if ($null -eq $healthBody) {
        throw "健康检查超时（30 秒内 $HealthUrl 未返回 HTTP 200）"
    }
    Write-Log "健康检查通过：$HealthUrl -> HTTP 200（$healthBody）"

    # 同步校验教练端首页与后台单页回退入口
    foreach ($checkUrl in @('http://127.0.0.1:8080/', 'http://127.0.0.1:8080/admin/courses')) {
        $pageResp = Invoke-WebRequest -Uri $checkUrl -UseBasicParsing -TimeoutSec 5
        if ($pageResp.StatusCode -ne 200) {
            throw "前端入口校验失败：$checkUrl 返回 HTTP $($pageResp.StatusCode)"
        }
        Write-Log "前端入口校验通过：$checkUrl -> HTTP 200"
    }

    Write-Log "发布成功！回退快照已保留于：$snapshotDir"
} catch {
    $deployErr = $_.Exception.Message
    Write-Log "发布过程发生错误：$deployErr"
    Write-Log "正在自动回退程序与前端静态文件（从 $snapshotDir）..."

    try {
        $svcRollback = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
        if ($null -ne $svcRollback -and $svcRollback.Status -ne 'Stopped') {
            Stop-Service -Name $ServiceName -Force
            $svcRollback.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30))
        }

        if (Test-Path -LiteralPath (Join-Path $snapshotDir 'api') -PathType Container) {
            Invoke-RobocopyMirror -Source (Join-Path $snapshotDir 'api') -Destination $apiDir -ExcludeFiles @('.env')
        }
        if (Test-Path -LiteralPath (Join-Path $snapshotDir 'worker') -PathType Container) {
            Invoke-RobocopyMirror -Source (Join-Path $snapshotDir 'worker') -Destination $workerDir
        }
        if (Test-Path -LiteralPath (Join-Path $snapshotDir 'db') -PathType Container) {
            Invoke-RobocopyMirror -Source (Join-Path $snapshotDir 'db') -Destination $dbDir
        }
        if (Test-Path -LiteralPath (Join-Path $snapshotDir 'web') -PathType Container) {
            Invoke-RobocopyMirror -Source (Join-Path $snapshotDir 'web') -Destination $webDir
        }

        Start-Service -Name $ServiceName
        $rollbackHealth = Wait-HealthCheck -Url $HealthUrl -TimeoutSeconds 30
        if ($null -ne $rollbackHealth) {
            Write-Log "自动回退成功：旧版服务已恢复运行（$HealthUrl -> HTTP 200）。"
        } else {
            Write-Log "警告：文件已回退，但旧版服务健康检查未通过，请立即检查 D:\school\logs\api-stderr.log。"
        }
    } catch {
        Write-Log "严重警告：自动回退过程中发生二次错误：$($_.Exception.Message)"
    }

    if ($migrationExecuted -and $null -ne $preDeployDump) {
        Write-Warning "注意：本次发布已执行过数据库迁移。如新迁移不向后兼容旧版代码，请按 docs/recovery.md 使用发布前备份恢复数据库："
        Write-Warning "  1) Stop-Service $ServiceName"
        Write-Warning "  2) D:\school\scripts\restore.ps1 -DumpFile `"$($preDeployDump.FullName)`" -TargetDb wanlong -RestoreRole wanlong_app -ForceOverwriteProd -SkipRowCountCompare"
        Write-Warning "  3) Start-Service $ServiceName"
    }

    throw "发布失败并已触发回退：$deployErr"
}
