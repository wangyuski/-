#Requires -Version 5.1
#Requires -RunAsAdministrator
<#
.SYNOPSIS
    通过 NSSM 注册并启动 FastAPI/uvicorn Windows 服务，配置 .env 权限与 Defender 排除项。
.DESCRIPTION
    严格遵循 T-23、R-46：
    1. 初始化标准目录结构（D:\school\*、D:\upload、D:\hls、D:\uploads-img、D:\backup）。
    2. 注册 Windows 服务（NSSM）：uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 2，
       开机自启、崩溃自动重启、日志按天/按大小轮转至 D:\school\logs。
    3. 锁定 D:\school\api\.env 权限：关闭继承，只允许管理员与服务账号读取。
    4. Windows Defender 仅排除 D:\hls、D:\pgdata 与 ffmpeg.exe 进程，绝不做全局排除。
#>
[CmdletBinding()]
param(
    [string]$ServiceName = 'WanlongApi',
    [string]$SchoolRoot = 'D:\school',
    [string]$NssmPath = '',
    [string]$BindHost = '127.0.0.1',
    [int]$Port = 8000,
    [int]$Workers = 2,
    [string]$ServiceAccount = 'NT AUTHORITY\SYSTEM',
    [SecureString]$ServicePassword = $null,
    [string]$PgServiceName = 'postgresql-x64-16',
    [switch]$SkipDefenderExclusions
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-Info {
    param([string]$Message)
    Write-Host "[install-api] $Message" -ForegroundColor Cyan
}

function Invoke-Nssm {
    param([string[]]$Arguments)
    & $script:ResolvedNssm @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "nssm 命令执行失败（退出码 $LASTEXITCODE）：$($Arguments -join ' ')"
    }
}

# 1. 安全红线检查（R-46）：只允许监听 127.0.0.1
if ($BindHost -ne '127.0.0.1') {
    throw "安全限制（R-46）：API 服务只允许监听 127.0.0.1，拒绝监听 '$BindHost'。"
}
if ($Workers -lt 1 -or $Workers -gt 4) {
    throw "Workers 参数超出合理范围（4 GB 内存服务器固定推荐 2 个 worker）：$Workers"
}

# 2. 创建标准目录结构（T-23 #1）
$requiredDirs = @(
    $SchoolRoot,
    (Join-Path $SchoolRoot 'api'),
    (Join-Path $SchoolRoot 'worker'),
    (Join-Path $SchoolRoot 'db'),
    (Join-Path $SchoolRoot 'venv'),
    (Join-Path $SchoolRoot 'web'),
    (Join-Path $SchoolRoot 'ffmpeg'),
    (Join-Path $SchoolRoot 'scripts'),
    (Join-Path $SchoolRoot 'logs'),
    (Join-Path $SchoolRoot 'packages'),
    'D:\upload',
    'D:\upload\tmp',
    'D:\upload\originals',
    'D:\hls',
    'D:\uploads-img',
    'D:\backup',
    'D:\backup\weekly'
)
foreach ($dir in $requiredDirs) {
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
        Write-Info "创建目录：$dir"
        New-Item -Path $dir -ItemType Directory -Force | Out-Null
    }
}

# 3. 定位 NSSM、uvicorn 与 .env
$nssmCandidates = @()
if (-not [string]::IsNullOrWhiteSpace($NssmPath)) {
    $nssmCandidates += $NssmPath
}
$nssmCandidates += @(
    (Join-Path $SchoolRoot 'scripts\nssm.exe'),
    'C:\Program Files\nssm\win64\nssm.exe',
    'C:\Program Files\nssm\nssm.exe'
)
$cmdNssm = Get-Command -Name 'nssm.exe' -ErrorAction SilentlyContinue
if ($null -ne $cmdNssm) {
    $nssmCandidates += $cmdNssm.Source
}

$script:ResolvedNssm = $null
foreach ($candidate in $nssmCandidates) {
    if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        $script:ResolvedNssm = $candidate
        break
    }
}
if ($null -eq $script:ResolvedNssm) {
    throw "未找到 nssm.exe。请将 nssm.exe 放入 D:\school\scripts\nssm.exe 或通过 -NssmPath 指定路径。"
}

$apiDir = Join-Path $SchoolRoot 'api'
$uvicornExe = Join-Path $SchoolRoot 'venv\Scripts\uvicorn.exe'
$envFile = Join-Path $apiDir '.env'
$logDir = Join-Path $SchoolRoot 'logs'

if (-not (Test-Path -LiteralPath $uvicornExe -PathType Leaf)) {
    throw "未找到 uvicorn：$uvicornExe。请先按 docs/deploy.md 创建 Python 3.12 虚拟环境并离线安装依赖。"
}
if (-not (Test-Path -LiteralPath $envFile -PathType Leaf)) {
    throw "未找到生产配置文件：$envFile。请先按 docs/deploy.md 生成 .env 并离线备份 3 个密钥。"
}

# 4. 锁定 .env 权限：仅允许 Administrators 与服务账号读取（T-23 #8）
Write-Info "锁定 $envFile 访问权限（关闭继承，仅允许管理员与服务账号读取）..."
& icacls.exe $envFile /inheritance:r /Q | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "禁用 $envFile 权限继承失败（退出码 $LASTEXITCODE）"
}

$envGrantArgs = @($envFile, '/grant:r', 'BUILTIN\Administrators:(F)')
if ($ServiceAccount -ieq 'NT AUTHORITY\SYSTEM' -or $ServiceAccount -ieq 'LocalSystem') {
    $envGrantArgs += @('/grant:r', 'NT AUTHORITY\SYSTEM:(R)')
} else {
    $envGrantArgs += @('/grant:r', "${ServiceAccount}:(R)")
}
$envGrantArgs += '/Q'
& icacls.exe @envGrantArgs | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "设置 $envFile 权限失败（退出码 $LASTEXITCODE）"
}

# 为服务账号授予运行时写目录权限（上传、HLS、图片、日志）
$rwAccount = if ($ServiceAccount -ieq 'LocalSystem') { 'NT AUTHORITY\SYSTEM' } else { $ServiceAccount }
foreach ($rwDir in @('D:\upload', 'D:\hls', 'D:\uploads-img', $logDir)) {
    & icacls.exe $rwDir /grant "${rwAccount}:(OI)(CI)M" /Q | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "设置目录读写权限失败：$rwDir（退出码 $LASTEXITCODE）"
    }
}

# 5. 注册或更新 NSSM Windows 服务
$existingSvc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($null -ne $existingSvc) {
    if ($existingSvc.Status -ne 'Stopped') {
        Write-Info "停止已有服务 $ServiceName ..."
        Stop-Service -Name $ServiceName -Force
        $existingSvc.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30))
    }
    Write-Info "更新已有 NSSM 服务 $ServiceName 配置..."
    Invoke-Nssm @('set', $ServiceName, 'Application', $uvicornExe)
} else {
    Write-Info "安装 NSSM 服务 $ServiceName ..."
    Invoke-Nssm @('install', $ServiceName, $uvicornExe)
}

$appArgs = "app.main:app --host $BindHost --port $Port --workers $Workers"
Invoke-Nssm @('set', $ServiceName, 'AppParameters', $appArgs)
Invoke-Nssm @('set', $ServiceName, 'AppDirectory', $apiDir)
Invoke-Nssm @('set', $ServiceName, 'DisplayName', 'Wanlong School API (FastAPI/uvicorn)')
Invoke-Nssm @('set', $ServiceName, 'Description', '万龙滑雪学校教练知识库与考试系统后端接口服务（127.0.0.1:8000）')
Invoke-Nssm @('set', $ServiceName, 'Start', 'SERVICE_AUTO_START')
Invoke-Nssm @('set', $ServiceName, 'AppEnvironmentExtra', "PYTHONUTF8=1", "PYTHONPATH=$apiDir")

# 异常退出自动重启（延迟 5 秒，防重启风暴阈值 10 秒）
Invoke-Nssm @('set', $ServiceName, 'AppExit', 'Default', 'Restart')
Invoke-Nssm @('set', $ServiceName, 'AppRestartDelay', '5000')
Invoke-Nssm @('set', $ServiceName, 'AppThrottle', '10000')

# 日志重定向与在线轮转（每日或每 20 MB 轮转）
$stdoutLog = Join-Path $logDir 'api-stdout.log'
$stderrLog = Join-Path $logDir 'api-stderr.log'
Invoke-Nssm @('set', $ServiceName, 'AppStdout', $stdoutLog)
Invoke-Nssm @('set', $ServiceName, 'AppStderr', $stderrLog)
Invoke-Nssm @('set', $ServiceName, 'AppStdoutCreationDisposition', '4')
Invoke-Nssm @('set', $ServiceName, 'AppStderrCreationDisposition', '4')
Invoke-Nssm @('set', $ServiceName, 'AppRotateFiles', '1')
Invoke-Nssm @('set', $ServiceName, 'AppRotateOnline', '1')
Invoke-Nssm @('set', $ServiceName, 'AppRotateSeconds', '86400')
Invoke-Nssm @('set', $ServiceName, 'AppRotateBytes', '20971520')

# 可选服务账号配置
if ($ServiceAccount -ine 'NT AUTHORITY\SYSTEM' -and $ServiceAccount -ine 'LocalSystem') {
    if ($null -eq $ServicePassword) {
        throw "指定非 SYSTEM 服务账号 '$ServiceAccount' 时必须同时提供 -ServicePassword。"
    }
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($ServicePassword)
    try {
        $plainPwd = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
        Invoke-Nssm @('set', $ServiceName, 'ObjectName', $ServiceAccount, $plainPwd)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

# 若本机存在 PostgreSQL 服务，则设置启动依赖，确保重启后数据库先于 API 就绪
$pgSvc = Get-Service -Name $PgServiceName -ErrorAction SilentlyContinue
if ($null -ne $pgSvc) {
    Write-Info "设置服务依赖：$ServiceName 依赖 $PgServiceName"
    Invoke-Nssm @('set', $ServiceName, 'DependOnService', $PgServiceName)
} else {
    Write-Warning "未找到数据库服务 '$PgServiceName'，暂未设置 DependOnService（若 PostgreSQL 服务名不同请通过 -PgServiceName 指定）。"
}

# 6. 配置 Windows Defender 排除项（T-23 #7：只排除 D:\hls、D:\pgdata 与 ffmpeg.exe）
if (-not $SkipDefenderExclusions) {
    if (Get-Command -Name 'Add-MpPreference' -ErrorAction SilentlyContinue) {
        Write-Info "配置 Windows Defender 排除项（仅限 D:\hls、D:\pgdata 与 ffmpeg.exe 进程）..."
        Add-MpPreference -ExclusionPath 'D:\hls'
        Add-MpPreference -ExclusionPath 'D:\pgdata'
        Add-MpPreference -ExclusionProcess 'ffmpeg.exe'
    } else {
        Write-Warning "当前系统未找到 Add-MpPreference 命令，跳过 Defender 排除项配置。"
    }
}

# 7. 启动服务并等待健康检查就绪
Write-Info "启动服务 $ServiceName ..."
Start-Service -Name $ServiceName

$healthUrl = "http://${BindHost}:${Port}/api/health"
$healthy = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    try {
        $resp = Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 3
        if ($resp.StatusCode -eq 200) {
            $healthy = $true
            Write-Info "健康检查通过：$healthUrl -> HTTP 200（$($resp.Content)）"
            break
        }
    } catch {
        # 等待 worker 启动完成
    }
}

if (-not $healthy) {
    throw "服务 $ServiceName 已启动，但 30 秒内 $healthUrl 未返回 HTTP 200，请检查 $stderrLog。"
}
