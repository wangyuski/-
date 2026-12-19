#Requires -Version 5.1
#Requires -RunAsAdministrator
<#
.SYNOPSIS
    配置 IIS 10 + ARR 3.0 + URL Rewrite（万龙滑雪学校教练知识库与考试系统）。
.DESCRIPTION
    严格遵循 T-23、R-46、R-48：
    1. 站点仅绑定 127.0.0.1:8080（禁止 0.0.0.0 或 *）。
    2. 启用 ARR 反向代理，关闭「转发时附加客户端端口」（includePortInXForwardedFor=false），
       代理响应超时设为 300 秒（00:05:00）。
    3. 请求体上限设为 32 MB（33554432 字节），保证 10 MB 视频分片上传顺利通过。
    4. /hls -> D:\hls，/img -> D:\uploads-img，均为只读静态虚拟目录且禁止列目录。
    5. 配置 .m3u8 与 .ts 的 MIME 类型，拦截 .key / key.info。
    6. 部署双 SPA 回退规则（/admin/* 与 /*），排除 /api、/hls、/img 和真实文件。
#>
[CmdletBinding()]
param(
    [string]$SiteName = 'WanlongSchool',
    [string]$AppPoolName = 'WanlongSchoolPool',
    [string]$WebRoot = 'D:\school\web',
    [string]$HlsRoot = 'D:\hls',
    [string]$ImgRoot = 'D:\uploads-img',
    [string]$LogRoot = 'D:\school\logs\iis',
    [string]$BindAddress = '127.0.0.1',
    [int]$Port = 8080,
    [string]$WebConfigTemplate = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-Info {
    param([string]$Message)
    Write-Host "[install-iis] $Message" -ForegroundColor Cyan
}

# 1. 安全红线检查（R-46）：禁止绑定到 127.0.0.1 以外的地址
if ($BindAddress -ne '127.0.0.1') {
    throw "安全限制（R-46）：本期只允许绑定 127.0.0.1，拒绝绑定到 '$BindAddress'。"
}

if ([string]::IsNullOrWhiteSpace($WebConfigTemplate)) {
    $WebConfigTemplate = Join-Path -Path $PSScriptRoot -ChildPath 'iis-web.config'
}
if (-not (Test-Path -LiteralPath $WebConfigTemplate -PathType Leaf)) {
    throw "未找到 IIS 配置模板：$WebConfigTemplate"
}

# 2. 检查 IIS、ARR 与 URL Rewrite 模块是否已安装
if (-not (Get-Module -ListAvailable -Name WebAdministration)) {
    throw "未安装 IIS WebAdministration 模块。请先安装 IIS（Web-Server）及管理工具后再运行本脚本。"
}
Import-Module WebAdministration

try {
    $null = Get-WebConfiguration -PSPath 'MACHINE/WEBROOT/APPHOST' -Filter 'system.webServer/proxy' -ErrorAction Stop
} catch {
    throw "未检测到 IIS ARR（Application Request Routing）模块，请先离线安装 ARR 3.0 后重试。"
}

try {
    $null = Get-WebConfiguration -PSPath 'MACHINE/WEBROOT/APPHOST' -Filter 'system.webServer/rewrite/rules' -ErrorAction Stop
} catch {
    throw "未检测到 IIS URL Rewrite 模块，请先离线安装 URL Rewrite 2.1 后重试。"
}

# 3. 准备目录
foreach ($dir in @($WebRoot, $HlsRoot, $ImgRoot, $LogRoot)) {
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) {
        Write-Info "创建目录：$dir"
        New-Item -Path $dir -ItemType Directory -Force | Out-Null
    }
}

# 4. 配置 ARR 反向代理（服务器级别）
Write-Info "配置 ARR 反向代理（开启代理、关闭附加客户端端口、超时 300 秒）..."
Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' `
    -Filter 'system.webServer/proxy' -Name 'enabled' -Value $true

# R-48：关闭 ARR 默认在 X-Forwarded-For 后附加客户端端口的行为
Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' `
    -Filter 'system.webServer/proxy' -Name 'includePortInXForwardedFor' -Value $false

# T-23 #4：响应超时 300 秒
Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' `
    -Filter 'system.webServer/proxy' -Name 'timeout' -Value ([TimeSpan]::FromSeconds(300))

# 尽量保留原始 Host 头并设置标准转发头名（兼容不同 ARR 3.0 小版本属性）
$proxyConfig = Get-WebConfiguration -PSPath 'MACHINE/WEBROOT/APPHOST' -Filter 'system.webServer/proxy'
$proxyAttrNames = @($proxyConfig.Attributes | ForEach-Object { $_.Name })
if ($proxyAttrNames -contains 'preserveHostHeader') {
    Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' `
        -Filter 'system.webServer/proxy' -Name 'preserveHostHeader' -Value $true
}
if ($proxyAttrNames -contains 'reverseRewriteHostInResponseHeaders') {
    Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' `
        -Filter 'system.webServer/proxy' -Name 'reverseRewriteHostInResponseHeaders' -Value $false
}
if ($proxyAttrNames -contains 'xForwardedForHeaderName') {
    Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' `
        -Filter 'system.webServer/proxy' -Name 'xForwardedForHeaderName' -Value 'X-Forwarded-For'
}

# 5. 创建或更新独立应用程序池（无托管代码，开机自启）
$poolPath = "IIS:\AppPools\$AppPoolName"
if (-not (Test-Path -LiteralPath $poolPath)) {
    Write-Info "创建应用程序池：$AppPoolName"
    New-WebAppPool -Name $AppPoolName | Out-Null
}
Set-ItemProperty -Path $poolPath -Name 'managedRuntimeVersion' -Value ''
Set-ItemProperty -Path $poolPath -Name 'autoStart' -Value $true
Set-ItemProperty -Path $poolPath -Name 'startMode' -Value 'AlwaysRunning'
Set-ItemProperty -Path $poolPath -Name 'processModel.idleTimeout' -Value ([TimeSpan]::Zero)

# 6. 创建或更新 IIS 站点（严格只绑定 127.0.0.1:8080）
$sitePath = "IIS:\Sites\$SiteName"
$expectedBindingInfo = "${BindAddress}:${Port}:"

if (-not (Test-Path -LiteralPath $sitePath)) {
    Write-Info "创建 IIS 站点：$SiteName（绑定 $expectedBindingInfo）"
    New-Website -Name $SiteName `
        -PhysicalPath $WebRoot `
        -ApplicationPool $AppPoolName `
        -IPAddress $BindAddress `
        -Port $Port | Out-Null
} else {
    Write-Info "更新已有 IIS 站点：$SiteName"
    Set-ItemProperty -Path $sitePath -Name 'physicalPath' -Value $WebRoot
    Set-ItemProperty -Path $sitePath -Name 'applicationPool' -Value $AppPoolName

    # 移除所有非 127.0.0.1:8080 的绑定，防止意外暴露
    $existingBindings = @(Get-WebBinding -Name $SiteName)
    $hasExpected = $false
    foreach ($binding in $existingBindings) {
        if ($binding.protocol -eq 'http' -and $binding.bindingInformation -eq $expectedBindingInfo) {
            $hasExpected = $true
        } else {
            Write-Info "移除多余绑定：$($binding.protocol) $($binding.bindingInformation)"
            Remove-WebBinding -Name $SiteName -Protocol $binding.protocol -BindingInformation $binding.bindingInformation
        }
    }
    if (-not $hasExpected) {
        New-WebBinding -Name $SiteName -Protocol 'http' -IPAddress $BindAddress -Port $Port | Out-Null
    }
}

Set-ItemProperty -Path $sitePath -Name 'serverAutoStart' -Value $true
Set-ItemProperty -Path $sitePath -Name 'logFile.directory' -Value $LogRoot

# 7. 配置只读静态虚拟目录 /hls 与 /img
function Set-ReadOnlyVirtualDirectory {
    param(
        [string]$VdirName,
        [string]$PhysicalPath
    )
    $vdirPath = "IIS:\Sites\$SiteName\$VdirName"
    if (-not (Test-Path -LiteralPath $vdirPath)) {
        Write-Info "创建虚拟目录 /$VdirName -> $PhysicalPath"
        New-WebVirtualDirectory -Site $SiteName -Name $VdirName -PhysicalPath $PhysicalPath | Out-Null
    } else {
        Write-Info "更新虚拟目录 /$VdirName -> $PhysicalPath"
        Set-ItemProperty -Path $vdirPath -Name 'physicalPath' -Value $PhysicalPath
    }
}

Set-ReadOnlyVirtualDirectory -VdirName 'hls' -PhysicalPath $HlsRoot
Set-ReadOnlyVirtualDirectory -VdirName 'img' -PhysicalPath $ImgRoot

# 8. 为 IIS 应用程序池与 IIS_IUSRS 授予静态目录只读权限（绝不授予写权限）
$appPoolIdentity = "IIS AppPool\$AppPoolName"
foreach ($staticDir in @($WebRoot, $HlsRoot, $ImgRoot)) {
    Write-Info "配置只读 NTFS 权限：$staticDir"
    & icacls.exe $staticDir /grant "${appPoolIdentity}:(OI)(CI)RX" /grant 'IIS_IUSRS:(OI)(CI)RX' /Q | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "icacls 设置只读权限失败：$staticDir（退出码 $LASTEXITCODE）"
    }
}

# 9. 复制 web.config 模板到站点根目录
$targetWebConfig = Join-Path -Path $WebRoot -ChildPath 'web.config'
Write-Info "部署站点配置：$targetWebConfig"
Copy-Item -LiteralPath $WebConfigTemplate -Destination $targetWebConfig -Force

# 10. 在 applicationHost.config 站点与虚拟目录 location 节同步加固（不被 web.config 复制覆盖）
Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' -Location $SiteName `
    -Filter 'system.webServer/directoryBrowse' -Name 'enabled' -Value $false
Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' -Location $SiteName `
    -Filter 'system.webServer/security/requestFiltering/requestLimits' `
    -Name 'maxAllowedContentLength' -Value 33554432

foreach ($vdir in @('hls', 'img')) {
    Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' -Location "$SiteName/$vdir" `
        -Filter 'system.webServer/directoryBrowse' -Name 'enabled' -Value $false
    Set-WebConfigurationProperty -PSPath 'MACHINE/WEBROOT/APPHOST' -Location "$SiteName/$vdir" `
        -Filter 'system.webServer/handlers' -Name 'accessPolicy' -Value 'Read'
}

# 11. 启动应用程序池与站点
if ((Get-WebAppPoolState -Name $AppPoolName).Value -ne 'Started') {
    Start-WebAppPool -Name $AppPoolName
}
if ((Get-WebsiteState -Name $SiteName).Value -ne 'Started') {
    Start-Website -Name $SiteName
} else {
    Restart-WebAppPool -Name $AppPoolName
}

Write-Info "IIS 站点 '$SiteName' 配置完成，当前绑定："
Get-WebBinding -Name $SiteName | Format-Table protocol, bindingInformation -AutoSize
