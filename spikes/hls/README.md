# T-03 手机加密播放技术验证（独立 Spike）

本目录用于提前在局域网真机上验证 **AES-128 加密 HLS + HttpOnly Cookie 鉴权** 在 iPhone（Safari、微信）与安卓（Chrome、微信）上的实际表现，不并入正式代码，不动正式服务器。

- 业务规则：`handoff/02-SPEC/rules.md`（R-16、R-19）
- 页面行为：`handoff/02-SPEC/pages.md` 第 2.1 节
- 转码命令：`handoff/03-tickets/T-10.md`（720p 1.2M + 540p 0.8M，AAC 64k，6 秒一片，AES-128 加密）
- 本地依赖：`spikes/hls/static/hls.min.js`（已内置锁定版本 `hls.js@1.7.5`，局域网零外网 CDN 依赖）

---

## 第一步：生成 60 秒加密测试视频

在仓库根目录执行（如已生成可跳过，或传入任意自定义 mp4 作为参数）：

```bash
spikes/hls/prepare_video.sh
# 可选：使用本地自定义视频
# spikes/hls/prepare_video.sh /path/to/sample.mp4
```

脚本会生成一段 60 秒带画面帧号/时间码计数器与 440Hz 周期蜂鸣音的测试视频，并使用 T-10 原版 FFmpeg 命令输出两档加密 HLS：

- `spikes/hls/media/hls/1/<32位随机>/{720p,540p}/index.m3u8`
- `spikes/hls/media/keys/1.key`（16 字节随机密钥，存放在 HLS 目录之外）
- `spikes/hls/media/meta.json`

`spikes/hls/media/` 已被 `spikes/hls/.gitignore` 忽略，不会进入 Git 仓库。

---

## 第二步：启动验证服务

在仓库根目录执行：

```bash
api/.venv/bin/python spikes/hls/server.py
```

默认监听 `0.0.0.0:8090`（可通过环境变量 `PORT=8091` 修改端口）。

### 电脑端先验证密钥保护（新开一个终端）

```bash
# 1. 无 Cookie 访问密钥：期望 401
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8090/api/hls/keys/1

# 2. 登录后访问密钥：期望 200 且返回 16 字节
COOKIE_JAR="$(mktemp)"
curl -s -c "$COOKIE_JAR" -X POST http://127.0.0.1:8090/api/spike/login -o /dev/null
curl -s -b "$COOKIE_JAR" -w '\nHTTP %{http_code}\n' http://127.0.0.1:8090/api/hls/keys/1 | head -c 16 | wc -c
rm -f "$COOKIE_JAR"
```

---

## 第三步：让同一 Wi-Fi 下的手机访问 8090 端口

### 情况 A：Linux 宿主机直接连 Wi-Fi

查看本机局域网 IP（如 `192.168.x.x`）：

```bash
hostname -I
```

手机连接同一 Wi-Fi 后，访问：`http://<电脑局域网IP>:8090/`。若开启了 `ufw`，测试期间临时放行 `sudo ufw allow 8090/tcp`，测完后关闭 `sudo ufw delete allow 8090/tcp`。

### 情况 B：WSL2（Windows 宿主机连 Wi-Fi）

1. 在 WSL2 中查看 WSL 内部 IP：
   ```bash
   hostname -I
   ```
2. 在 **Windows 管理员 PowerShell** 中查看 Windows 的 Wi-Fi 局域网 IP（`ipconfig`），并添加端口转发与临时防火墙规则（将 `<WSL_IP>` 替换为上一步查到的 IP）：
   ```powershell
   netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=8090 connectaddress=<WSL_IP> connectport=8090
   New-NetFirewallRule -DisplayName "T03-HLS-Spike-8090" -Direction Inbound -Protocol TCP -LocalPort 8090 -Action Allow
   ```
3. 手机连接同一 Wi-Fi 后，访问：`http://<Windows局域网IP>:8090/`。
4. **测试完成后清理转发与防火墙规则**：
   ```powershell
   netsh interface portproxy delete v4tov4 listenaddress=0.0.0.0 listenport=8090
   Remove-NetFirewallRule -DisplayName "T03-HLS-Spike-8090"
   ```

---

## 第四步：真机逐项测试步骤

需至少覆盖 **4 个环境**：
1. iPhone — Safari
2. iPhone — 微信内置浏览器（把 `http://<局域网IP>:8090/` 发到文件传输助手打开；若微信拦截局域网 IP 打不开，如实记录「待上线阶段用正式域名复测」）
3. 安卓 — Chrome
4. 安卓 — 微信内置浏览器

每个环境按顺序验证：

1. **未登录拦截检查**：
   - 打开 `http://<局域网IP>:8090/`，点击「测试当前状态访问密钥 /api/hls/keys/1」，确认返回 `HTTP 401`。
   - 可选：点「直接进入播放页」，确认未登录时无法解密播放，且「服务端密钥请求实测」显示 `HTTP 401 | has_cookie=false`。
2. **登录与播放检查**：
   - 返回登录页 `/`，点击「模拟登录（种 HttpOnly Cookie 并进入播放页）」。
   - 确认顶部显示「已登录 (Cookie 有效)」，记录实际使用的引擎（`hls.js@1.7.5` 或 `native <video> HLS`）。
   - 点击播放视频，观察画面时间码跳动与蜂鸣音是否正常；切换 `540p (0.8M)` 与 `720p (1.2M)` 确认两档都能播放。
   - 刷新「服务端密钥请求实测」栏，确认出现 `HTTP 200 | has_cookie=true | valid=true`（**重点验证 iPhone Safari / iPhone 微信原生播放器是否带 Cookie**）。
3. **拖动限制检查**：
   - 正常观看约 8–10 秒后，点击「测试快进 +15s（应弹回）」或手动把进度条拖到未看区间，确认弹回已看位置并提示「请先看完前面的内容」。
   - 点击「回退 -5s（应允许）」或手动往回拖，确认允许回看。
4. **倍速拦截检查**：
   - 点击「测试 2x 倍速（应改回 1x）」，确认事件日志出现 `ratechange` 与 `rate_clamped`，且播放速度恢复 `1.00x`。
   - 同时检查原生控件上是否出现了系统自带倍速菜单；如出现，尝试切换并观察 `ratechange` 是否能强行改回 `1x`。
5. **切后台与锁屏检查**：
   - 播放中切到手机桌面或其他 App，等待 6–10 秒后切回，查看日志中 `visibilitychange` 是否触发暂停、切回后是否保持暂停（无后台继续播放）。
   - 播放中按下手机电源键锁屏，等待 6–10 秒后解锁，听声音是否立即停止，并查看日志中 `visibilitychange` / `pause` / `lock_or_suspend_gap` 记录。
6. **内联播放检查**：
   - 观察播放时是否按 `playsinline` 在页面内播放，还是被浏览器/微信强制劫持全屏。
7. **导出记录**：
   - 点击页面「复制测试摘要」，将结果整理填入 `spikes/hls/RESULT.md`。

---

## 第五步：填写 `spikes/hls/RESULT.md` 并验收

```bash
cp spikes/hls/RESULT.template.md spikes/hls/RESULT.md
# 编辑 spikes/hls/RESULT.md 填入上述真机实测结果
```

填写完成后运行工单 T-03 验收命令（启动服务的情况下）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8090/api/hls/keys/1     # 期望 401
test -s spikes/hls/RESULT.md && echo PASS
```

> **红线提醒**：如果某台真机无法播放加密 HLS 或密钥请求不带 Cookie，**切勿去掉加密或登录校验**，请如实记录现象并报告给负责人评估播放器方案。
