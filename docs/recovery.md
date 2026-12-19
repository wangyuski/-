# 万龙滑雪学校教练知识库与考试系统 · 备份、恢复与应急手册

> **【最高优先级警示 · 密钥离线保管】**
>
> **`PHONE_HMAC_KEY`、`DATA_ENC_KEY`、`PIN_PEPPER` 必须另存一份到服务器以外的安全位置，丢失后备份里的手机号、PIN 和视频密钥都无法使用。**
>
> 具体后果：
> - 丢失 `PHONE_HMAC_KEY`：无法通过手机号检索教练，全部教练将无法登录。
> - 丢失 `DATA_ENC_KEY`：无法解密库中加密存储的手机号（`coaches.phone_enc`）与全部视频的 AES-128 播放密钥（`materials.hls_key_enc`），所有已转码视频全部不可播放。
> - 丢失 `PIN_PEPPER`：全部教练的 PIN 哈希无法校验，必须全部重新生成并发放初始 PIN。

---

## 1. 备份策略与已知风险（R-47、D-06）

| 类别 | 计划时间 | 存放路径 | 保留策略 | 执行脚本 |
|---|---|---|---|---|
| 每日备份 | 每日 `02:30` | `D:\backup\wanlong-YYYYMMDD-HHMMSS.dump` | 保留 **7 天**（R-47） | `D:\school\scripts\backup.ps1` |
| 每周归档 | 每周一 `02:30` | `D:\backup\weekly\wanlong-YYYYMMDD-HHMMSS.dump` | 保留 **30 天**（R-47） | `D:\school\scripts\backup.ps1` |
| 发布前备份 | 每次发布自动触发 | `D:\backup\wanlong-YYYYMMDD-HHMMSS.dump` | 同每日策略 | `D:\school\scripts\deploy.ps1` |

### 同盘风险提示（待拍板项 D-06）
- 当前服务器的 C 盘与 D 盘位于**同一块物理磁盘**上，按本期口径（D-06「现在怎么做」）仅做本机 `D:\backup` 备份，**不做异地备份**。
- **风险**：若服务器物理硬盘整盘损坏，实时数据库（`D:\pgdata`）与同盘备份（`D:\backup`）将同时丢失。项目负责人需在正式大规模考核上线前拍板 D-06（例如安排人工定期拷出周备份到外部加密移动存储）。
- **视频文件说明**：按 R-16，视频发布成功后服务器会自动删除原片 mp4，仅保留 `D:\hls` 加密分片；**视频制作人必须长期保留全部视频母版**，以备极端整盘损坏时重新上传转码。

---

## 2. 手动备份与备份检查

在管理员 PowerShell 中随时可触发一次即时备份：

```powershell
D:\school\scripts\backup.ps1
Get-ChildItem D:\backup\*.dump | Sort-Object LastWriteTime -Descending | Select-Object -First 5 Name, Length, LastWriteTime
```

检查每日定时备份日志：

```powershell
Get-Content D:\school\logs\backup.log -Tail 30
```

---

## 3. 例行恢复演练（不触碰正式库）

建议每月初或重大考核前执行一次恢复演练，将最新备份恢复到独立测试库 `wanlong_restore_check`，并逐表比对全部 **20 张业务表**行数：

```powershell
D:\school\scripts\restore.ps1 -Latest -TargetDb wanlong_restore_check
```

预期输出：
- 20 张业务表（`coaches`、`admin_users`、`sessions`、`login_attempts`、`app_settings`、`courses`、`course_targets`、`course_categories`、`materials`、`uploads`、`transcode_jobs`、`coach_courses`、`progress`、`questions`、`exams`、`exam_items`、`exam_events`、`relearn_tasks`、`import_batches`、`audit_logs`）逐一显示 `PASS`。
- 末尾出现绿色提示：`RESTORE_VERIFY_PASS（20/20 张业务表行数完全一致）`。

演练完成后，**经人工确认**再删除临时演练库以释放空间：

```powershell
& 'C:\Program Files\PostgreSQL\16\bin\psql.exe' -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "DROP DATABASE wanlong_restore_check;"
```

> 若演练库 `wanlong_restore_check` 已存在，直接再次执行 `restore.ps1` 会出于安全保护拒绝覆盖；经确认是旧演练库后，可先删除该库或追加 `-RecreateTarget` 重建。

---

## 4. 灾难恢复流程（正式库损坏或重装服务器）

> **安全铁律（AGENTS.md #5）**：覆盖正式库前必须先取得负责人书面/口头确认，并先留存当前现场快照（若数据库仍可读取）。

### 场景 A：仅数据库误操作/损坏，服务器与磁盘完好

1. **停止后端接口服务**，防止恢复期间继续写入：
   ```powershell
   Stop-Service WanlongApi
   ```
2. **确认选用的备份文件**（来自 `D:\backup\` 或 `D:\backup\weekly\`）：
   ```powershell
   Get-ChildItem D:\backup\*.dump, D:\backup\weekly\*.dump | Sort-Object LastWriteTime -Descending | Select-Object FullName, Length, LastWriteTime
   ```
3. **先恢复到临时库校验备份本身完好**：
   ```powershell
   D:\school\scripts\restore.ps1 -DumpFile D:\backup\wanlong-YYYYMMDD-HHMMSS.dump -TargetDb wanlong_restore_check -SkipRowCountCompare
   ```
4. **经负责人确认后，恢复覆盖正式库 `wanlong`**（脚本会强制要求输入 `YES-OVERWRITE-wanlong` 二次确认，并通过 `-RestoreRole wanlong_app` 直接将库与全部对象属主恢复给非超级用户 `wanlong_app`）：
   ```powershell
   D:\school\scripts\restore.ps1 -DumpFile D:\backup\wanlong-YYYYMMDD-HHMMSS.dump -TargetDb wanlong -RestoreRole wanlong_app -ForceOverwriteProd -SkipRowCountCompare
   ```
5. **启动服务并做端到端核验**：
   ```powershell
   Start-Service WanlongApi
   (Invoke-WebRequest http://127.0.0.1:8080/api/health -UseBasicParsing).StatusCode
   ```
6. **功能与密钥一致性核验**（必须全部验证）：
   - 用后台管理员账号登录，查看看板、花名册与成绩记录；
   - 用一名已知测试教练账号登录（验证 `PHONE_HMAC_KEY` 与 `PIN_PEPPER` 正常）；
   - 预览一个已发布视频（验证 `DATA_ENC_KEY` 能正确解密 `hls_key_enc` 且 `D:\hls` 文件可正常播放）。

### 场景 B：整机重建 / 更换新服务器

1. 按 [`docs/deploy.md`](deploy.md) 完成 PostgreSQL 16、Python 3.12、FFmpeg 7、NSSM、IIS + ARR + URL Rewrite 与代码部署。
2. 从服务器以外的安全保管位置取回离线保存的 **`PHONE_HMAC_KEY`、`DATA_ENC_KEY`、`PIN_PEPPER`**，精确填入新服务器的 `D:\school\api\.env`（切勿重新生成，否则备份中的密文与哈希全部失效）。
3. 若保有 `D:\hls` 与 `D:\uploads-img` 静态文件拷贝，还原到对应目录；若未保留，需在数据库恢复后由管理员用制作人保存的视频母版重新上传转码并替换图文图片。
4. 按上文「场景 A」第 4–6 步恢复数据库、启动服务并执行端到端核验；随后运行 `install-api.ps1`、`install-iis.ps1`、`install-tasks.ps1` 完成部署。

---

## 5. 发布失败回退流程

`D:\school\scripts\deploy.ps1` 在发布失败时已内置**自动文件回退**：
- 自动停止 `WanlongApi`；
- 从 `D:\school\rollback\<时间戳>\` 还原旧版 `api\`（保留 `.env` 不动）、`worker\`、`db\`、`web\`；
- 自动重启 `WanlongApi` 并校验 `http://127.0.0.1:8080/api/health`。

若本次发布已执行过数据库迁移（`python -m app.migrate`）且新迁移不兼容旧版代码，`deploy.ps1` 会在控制台打印发布前备份文件路径。此时按「场景 A」步骤将数据库回退至该发布前 `.dump` 文件即可。

---

## 6. 常见运维故障排查

| 现象 | 排查命令 / 处理方式 |
|---|---|
| `http://127.0.0.1:8080/api/health` 返回 502 / 503 | 1) 检查服务状态：`Get-Service WanlongApi, postgresql-x64-16, W3SVC`；2) 查看错误日志：`Get-Content D:\school\logs\api-stderr.log -Tail 50`；3) 直连 `http://127.0.0.1:8000/api/health` 区分是后端还是 IIS/ARR 问题。 |
| 视频大文件分片上传返回 413 或超时 | 复核 `D:\school\web\web.config` 中 `maxAllowedContentLength="33554432"`（32 MB）与 ARR `timeout` 为 `00:05:00`（300 秒）。 |
| 客户端 IP 限速或清晰度判定异常（R-18、R-48） | 确认 ARR `includePortInXForwardedFor` 为 `False`，且 `.env` 中 `LAN_CIDRS` 包含目标内网段。 |
| 夜间转码任务卡死在 `running` | worker 下次启动时会自动回收心跳超过 10 分钟未更新的任务并按 R-15 重试（最多 3 次尝试）；排查日志：`Get-Content D:\school\logs\transcode.log -Tail 80`。 |
| 上传提示磁盘空间不足（`STORAGE_LOW`，R-17） | 检查 D 盘剩余空间：`Get-PSDrive D`；手动运行一次清理脚本释放过期上传与残留原片：`D:\school\scripts\cleanup.ps1`。 |
