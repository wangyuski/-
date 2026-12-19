# 万龙滑雪学校教练知识库与考试系统 · Windows Server 2022 部署指南

本文档用于将系统部署到 **Windows Server 2022** 单机环境，实现**仅本机回环访问**（`http://127.0.0.1:8080`，R-46）并在服务器重启且无人登录桌面时自动恢复全部服务。

> **红线提醒**
> - 本期**不开放公网或局域网端口**，不配置 Windows 防火墙入站放行规则，严禁任何服务绑定 `0.0.0.0` 或 `*`（R-46）。
> - **不使用 Docker、Redis、外部云服务**；**服务器上不安装 Node.js**，前端在开发机预构建后拷贝 `web/dist` 上线。
> - 卸载软件、删除数据、覆盖数据库或修改系统安全策略前，必须先取得负责人确认。

---

## 1. 服务器规格与资源预算（`01-PRD.md` §5）

| 项目 | 规格 / 预算 |
|---|---|
| 操作系统与硬件 | Windows Server 2022，2 vCPU，4 GB 内存；C 盘可用 78 GB，D 盘 119 GB（同物理盘） |
| 技术栈 | IIS 10 + ARR 3.0 + URL Rewrite 2.1、Python 3.12、FastAPI + uvicorn（2 workers）、PostgreSQL 16、FFmpeg 7、Vue 3（预构建静态文件）、NSSM |
| 内存预算 | Windows 系统 ~1.2 GB、IIS ~0.4 GB、API（2 workers）~0.3 GB、PostgreSQL ~0.8 GB、夜间转码 ~0.5 GB（余量 >0.8 GB） |

---

## 2. 目录规划（T-23 #1）

PostgreSQL 程序安装在 **C 盘**（默认 `C:\Program Files\PostgreSQL\16`），所有业务代码、数据、媒体与备份均放在 **D 盘**：

```text
C:\Program Files\PostgreSQL\16\   # PostgreSQL 16 程序目录
D:\pgdata\                        # PostgreSQL 16 数据目录
D:\upload\                        # 视频上传暂存（tmp\）与待转码原片（originals\）
D:\hls\                           # 加密 HLS 输出（IIS /hls 只读映射）
D:\uploads-img\                   # 图文资料图片（IIS /img 只读映射）
D:\backup\                        # 每日备份（保留 7 天，R-47）
D:\backup\weekly\                 # 每周一归档备份（保留 30 天，R-47）
D:\school\
  ├── api\                        # 后端代码、requirements.txt、.env（严格 ACL）
  ├── worker\                     # 夜间转码 worker（worker\transcode.py）
  ├── db\migrations\              # 数据库 SQL 迁移脚本
  ├── venv\                       # Python 3.12 虚拟环境
  ├── web\                        # 预构建前端静态文件（web\dist\*）与 web.config
  ├── ffmpeg\                     # ffmpeg.exe 与 ffprobe.exe（FFmpeg 7）
  ├── scripts\                    # 7 个运维 PowerShell 脚本、iis-web.config、nssm.exe
  ├── logs\                       # API、转码、备份、清理、发布、IIS 日志
  └── packages\                   # 离线 Python wheel 包目录
```

---

## 3. 在开发机准备离线发布包（不在服务器装 Node）

在可联网的开发机上准备以下离线产物，拷贝至服务器 `D:\release\init\`：

1. **构建前端静态产物**：
   ```bash
   cd web
   npm ci
   npm run build
   # 校验 web/dist/index.html 与 web/dist/admin/index.html 均已生成，且不含外部 CDN/URL
   ```
2. **下载 Windows 64 位 Python 3.12 锁定版本 wheel 包**：
   ```bash
   mkdir -p packages
   pip download -r api/requirements.txt -d packages \
     --platform win_amd64 --python-version 312 --implementation cp --only-binary=:all:
   ```
3. **准备离线安装包**（拷贝到服务器临时安装目录）：
   - PostgreSQL 16 Windows x64 安装程序
   - Python 3.12.x Windows x64 安装程序
   - FFmpeg 7 Windows x64 静态构建包（提取 `ffmpeg.exe`、`ffprobe.exe`）
   - NSSM 2.24+ Windows x64（提取 `nssm.exe`）
   - IIS URL Rewrite 2.1（`rewrite_amd64_zh-CN.msi` 或英文版）
   - IIS Application Request Routing 3.0（`requestRouter_amd64.msi` 及依赖的 External Disk Cache / Web Farm Framework）
4. **整理代码包**：将 `api/`（不含 `.env` 与 `.venv`）、`worker/`、`db/`、`web/dist/`、`scripts/`、`packages/` 放入 `D:\release\init\`。

---

## 4. 安装 PostgreSQL 16 并调优配置（T-23 #5）

1. 运行 PostgreSQL 16 安装程序：
   - **Installation Directory**：`C:\Program Files\PostgreSQL\16`
   - **Data Directory**：`D:\pgdata`
   - **Port**：`5432`
   - 设置强密码给超级用户 `postgres` 并妥善保管；Locale 选择 `C` 或 `Chinese (Simplified), China`（库编码统一为 `UTF8`）。
2. 编辑 `D:\pgdata\postgresql.conf`，确认/修改以下参数（适配 4 GB 内存与本机回环限制）：
   ```ini
   listen_addresses = '127.0.0.1'
   port = 5432
   shared_buffers = 512MB
   max_connections = 50
   work_mem = 8MB
   effective_cache_size = 1GB
   timezone = 'UTC'
   log_timezone = 'Asia/Shanghai'
   ```
3. 检查 `D:\pgdata\pg_hba.conf`，**只保留本机回环规则**，禁止 `0.0.0.0/0` 或局域网段：
   ```text
   host    all             all             127.0.0.1/32            scram-sha-256
   host    all             all             ::1/128                 scram-sha-256
   ```
4. 重启 PostgreSQL 服务（管理员 PowerShell）：
   ```powershell
   Restart-Service postgresql-x64-16
   ```
5. 创建**非超级用户**的应用数据库角色 `wanlong_app` 与正式库 `wanlong`（**请先生成强随机密码替换 `<STRONG_APP_DB_PASSWORD>`**）：
   ```powershell
   & 'C:\Program Files\PostgreSQL\16\bin\psql.exe' -h 127.0.0.1 -p 5432 -U postgres -d postgres
   ```
   在 `psql` 中执行：
   ```sql
   CREATE ROLE wanlong_app LOGIN
     NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
     PASSWORD '<STRONG_APP_DB_PASSWORD>';

   CREATE DATABASE wanlong
     OWNER wanlong_app
     ENCODING 'UTF8';

   REVOKE CREATE ON SCHEMA public FROM PUBLIC;
   \c wanlong
   GRANT ALL ON SCHEMA public TO wanlong_app;
   \q
   ```
6. （推荐）为执行恢复演练的管理员账号配置免交互密码文件 `%APPDATA%\postgresql\pgpass.conf`（单行格式 `127.0.0.1:5432:*:postgres:<POSTGRES_PASSWORD>`，并用 `icacls` 限制仅管理员本人可读），便于 `restore.ps1` 自动建库并校验恢复结果。

---

## 5. 安装 Python 3.12、FFmpeg 7、NSSM 与部署应用文件

1. 安装 Python 3.12 到 `C:\Program Files\Python312`（勾选 `Add python.exe to PATH` 和 `Install for all users`）。
2. 创建基础目录并拷贝初始代码与二进制工具（管理员 PowerShell）：
   ```powershell
   $dirs = @(
     'D:\school\api','D:\school\worker','D:\school\db','D:\school\venv',
     'D:\school\web','D:\school\ffmpeg','D:\school\scripts','D:\school\logs',
     'D:\school\packages','D:\upload\tmp','D:\upload\originals',
     'D:\hls','D:\uploads-img','D:\backup\weekly'
   )
   $dirs | ForEach-Object { New-Item -Path $_ -ItemType Directory -Force | Out-Null }

   robocopy D:\release\init\api      D:\school\api      /MIR /XD __pycache__ .venv
   robocopy D:\release\init\worker   D:\school\worker   /MIR /XD __pycache__
   robocopy D:\release\init\db       D:\school\db       /MIR
   robocopy D:\release\init\web\dist D:\school\web      /MIR
   robocopy D:\release\init\scripts  D:\school\scripts  /E
   robocopy D:\release\init\packages D:\school\packages /MIR
   ```
3. 将 `ffmpeg.exe` 与 `ffprobe.exe` 放入 `D:\school\ffmpeg\`；将 `nssm.exe` 放入 `D:\school\scripts\nssm.exe`。验证 FFmpeg：
   ```powershell
   D:\school\ffmpeg\ffmpeg.exe -version | Select-Object -First 2
   D:\school\ffmpeg\ffprobe.exe -version | Select-Object -First 2
   ```
4. 创建虚拟环境并**完全离线**安装 Python 依赖：
   ```powershell
   & 'C:\Program Files\Python312\python.exe' -m venv D:\school\venv
   D:\school\venv\Scripts\pip.exe install --no-index --find-links D:\school\packages -r D:\school\api\requirements.txt
   ```

---

## 6. 生成生产配置 `D:\school\api\.env` 并离线保管密钥

1. 使用 Python 生成 3 个高熵随机密钥：
   ```powershell
   D:\school\venv\Scripts\python.exe -c "import os,base64,secrets; print('PHONE_HMAC_KEY=' + secrets.token_hex(32)); print('DATA_ENC_KEY=' + base64.b64encode(os.urandom(32)).decode()); print('PIN_PEPPER=' + secrets.token_hex(32))"
   ```
2. **立即将上述 3 个密钥另存到服务器以外的安全位置**（如加密密码库/离线保密介质，详见 [`docs/recovery.md`](recovery.md)）。
3. 创建 `D:\school\api\.env`（UTF-8 无 BOM）：
   ```dotenv
   APP_ENV=prod
   DATABASE_URL=postgresql://wanlong_app:<URL_ENCODED_APP_DB_PASSWORD>@127.0.0.1:5432/wanlong

   PHONE_HMAC_KEY=<替换为步骤1生成的随机值>
   DATA_ENC_KEY=<替换为步骤1生成的32字节base64值>
   PIN_PEPPER=<替换为步骤1生成的随机值>

   # 本期仅服务器本机 HTTP 访问（R-46）；未来启用 HTTPS 时必须改为 true
   COOKIE_SECURE=false

   # 局域网网段列表（R-18 内外网清晰度判断）
   LAN_CIDRS=127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16

   UPLOAD_DIR=D:\upload
   HLS_DIR=D:\hls
   IMAGE_DIR=D:\uploads-img
   FFMPEG_DIR=D:\school\ffmpeg
   MIN_FREE_GB=15
   ```
   > **提示**：如数据库密码包含 `@`、`:`、`/`、`%` 等特殊字符，请先做 URL 编码再写入 `DATABASE_URL`。

---

## 7. 初始化数据库结构与首个管理员账号

```powershell
Set-Location D:\school\api
$env:PYTHONUTF8 = '1'
D:\school\venv\Scripts\python.exe -m app.migrate

# 创建首个超级管理员（切勿在正式库执行 --demo --reset！）
D:\school\venv\Scripts\python.exe -m app.seed --admin wl_admin --display-name "系统管理员"
```

记录输出的一次性初始密码，首次登录后台时系统会强制修改密码。

---

## 8. 安装 IIS 10 + ARR 3.0 + URL Rewrite 2.1

1. 启用 IIS 核心角色（管理员 PowerShell）：
   ```powershell
   Install-WindowsFeature -Name Web-Server, Web-Static-Content, Web-Default-Doc, `
     Web-Http-Errors, Web-Http-Logging, Web-Request-Monitor, Web-Filtering, `
     Web-Stat-Compression, Web-Mgmt-Console, Web-Scripting-Tools
   ```
2. 依次运行离线 MSI 安装包：
   - 安装 **URL Rewrite 2.1**
   - 安装 **Application Request Routing 3.0**（及其附带组件）
3. 建议停止或移除默认的 `Default Web Site`（若不需要 80 端口），避免监听无关端口（修改前确认服务器上无其他业务占用 IIS 默认站点）。

---

## 9. 执行 3 个自动化安装脚本

以**管理员身份**打开 PowerShell，依次执行：

```powershell
# 1. 注册 NSSM API 服务（127.0.0.1:8000，2 workers）、锁定 .env 权限、配置 Defender 排除项
D:\school\scripts\install-api.ps1

# 2. 配置 IIS 站点（仅 127.0.0.1:8080）、ARR（关闭附加端口、超时 300s）、32MB 上限、/hls & /img、MIME、双 SPA 回退
D:\school\scripts\install-iis.ps1

# 3. 注册 3 个定时任务（22:00 转码、02:30 备份、03:00 清理，不依赖桌面登录）
D:\school\scripts\install-tasks.ps1
```

> **Defender 排除项说明（T-23 #7）**：`install-api.ps1` **仅**排除 `D:\hls`、`D:\pgdata` 目录与 `ffmpeg.exe` 进程，保持系统实时防护开启。如需人工复核可执行 `Get-MpPreference | Select-Object ExclusionPath, ExclusionProcess`。

---

## 10. 验收检查清单（T-23）

在服务器管理员 PowerShell 中逐条执行以下命令并确认全部通过：

```powershell
# 1. 接口健康检查（期望 200）
(Invoke-WebRequest http://127.0.0.1:8080/api/health -UseBasicParsing).StatusCode

# 2. 教练端首页（期望 200）
(Invoke-WebRequest http://127.0.0.1:8080/ -UseBasicParsing).StatusCode

# 3. 后台 SPA 路由回退（期望 200）
(Invoke-WebRequest http://127.0.0.1:8080/admin/courses -UseBasicParsing).StatusCode

# 4. 端口监听地址校验（期望 8080、8000、5432 全部仅绑定 127.0.0.1，绝不出现 0.0.0.0 或 ::）
Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -in 8080,8000,5432 } | Select-Object LocalAddress,LocalPort

# 5. 手动触发一次备份，确认生成非空 .dump 文件
D:\school\scripts\backup.ps1
Get-ChildItem D:\backup\*.dump | Sort-Object LastWriteTime | Select-Object -Last 1

# 6. 恢复演练并核对全部 20 张业务表行数（期望 RESTORE_VERIFY_PASS）
D:\school\scripts\restore.ps1 -Latest -TargetDb wanlong_restore_check

# 7. 检查 .env 权限（仅 Administrators 与服务账号）
icacls D:\school\api\.env
```

**重启自恢复验证（V-40）**：
1. 重启服务器，**不要登录 Windows 桌面**。
2. 等待约 1–2 分钟后（或远程执行/短暂登录后立即检查），执行第一条健康检查命令，应直接返回 `200`，且 `WanlongApi`、`postgresql-x64-16`、`W3SVC` 均处于 `Running` 状态。

---

## 11. 后续版本升级发布

后续版本更新统一使用 `deploy.ps1`（先备份、再停服更新、再迁移、启服验活，失败自动回退）：

```powershell
# 在开发机打包好新版本（含预构建 web\dist\ 与新增 wheels）拷贝至 D:\release\YYYYMMDD 后执行：
D:\school\scripts\deploy.ps1 -ReleaseDir D:\release\YYYYMMDD
```
