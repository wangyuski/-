# 万龙滑雪学校 · 教练知识库与考试系统：总验收记录（T-24）

> 依据：`handoff/99-verify.md`、`handoff/02-SPEC/rules.md`、`handoff/03-tickets/T-24.md`  
> 记录日期：2026-12-20（开发环境自动化总验收完成；实机/真机/原卷项待人工窗口在目标服务器逐条复核并补填最终证据）  
> 基线提交：`1978a6b`（`handoff/` 相对初始基线 `22734b6` 改动行数为 `0`）  
> **安全提醒**：正式库严禁执行 `--demo --reset`。本文件中已验证项均在开发库 `wanlong_dev` 与隔离测试库上完成。

---

## 1. 自动检查（V-01 至 V-03）

| 编号｜状态｜实际结果｜证据 |
|---|
| V-01｜通过（T-03 待真机记录）｜T-01 至 T-22 全部工单均由独立验收 Worker 审查并逐单跑通验收命令；总回归 174 项后端单测 + 8 项离线转题单测 + 15 项 Playwright 端到端测试全部一次通过，前端构建产物 `web/dist/**/*.html` 零外部 URL｜`cd api && .venv/bin/python -m pytest -q` → `174 passed`；`tools/docx2xlsx` → `8 passed`；`cd web && npm run build && npx playwright test` → `15 passed`；`grep -rnE "https?://" web/dist --include="*.html"` → 0 匹配；详见第 6 节逐单提交清单 |
| V-02｜通过｜新建空库 `wanlong_v02_check`，执行 `db/migrations/001_init.sql`（与 `handoff/02-SPEC/data-model.sql` 逐字节一致）后再执行 `handoff/verify/schema_check.sql`，全部 20 张表与约束断言通过｜输出 `NOTICE: SCHEMA_CHECK_PASS`，退出码 `0` |
| V-03｜待实机验收｜Windows Server 2022 全部 7 个部署/备份/恢复/清理 PowerShell 脚本、`scripts/iis-web.config`、`docs/deploy.md`、`docs/recovery.md` 已完成并经独立静态/安全复审通过（commit `2414e7a`）；本地已实测 `pg_dump -Fc` → `pg_restore` → 20 张业务表行数 100% 一致；服务器本机 IIS/ARR/NSSM/重启命令待管理员权限与安装窗口在目标 Server 2022 上执行｜`scripts/*.ps1` UTF-8 BOM + CRLF + 语法平衡 + 零 `0.0.0.0`；本地 PG 恢复演练 `RESTORE_VERIFY_PASS (20/20 tables matched)`；待补服务器实机 PowerShell 输出 |

---

## 2. 业务场景（V-10 至 V-28）

> 说明：以下标「通过（开发环境已验证）」的项目均已通过对应自动化/端到端测试实测验证；上目标 Windows Server 2022 后仍须用虚构测试账号走一遍实机人工复核。标「待人工/实机验收」的项目依赖真实素材（原卷 Word、10–20 分钟真实滑行视频、真机手机或服务器本机）。

| 编号｜状态｜实际结果｜证据 |
|---|
| V-10｜通过（开发环境已验证）｜使用 18 列 422 行虚构样本花名册预检与提交：无手机号 12、测试账号 9、默认新增 413、提交后原始数据 `payload_enc` 清空，停用者登录被拒｜T-06 验收 11/11 PASS + `api/tests/test_roster.py`（11 passed）+ `web/tests/admin-base.spec.ts`（commit `e21b4ec`、`1e268ed`） |
| V-11｜通过（开发环境已验证）｜测试丙初始 PIN 首次登录强制跳改 PIN，改完前访问其他接口返回 `403 PIN_CHANGE_REQUIRED`；第二台设备登录后第一台立即失效返回 `401 SESSION_REPLACED` 并弹窗提示｜T-04 验收 19/19 PASS + `api/tests/test_auth_coach.py`（22 passed）+ `web/tests/coach-learn.spec.ts` #1/#3（commit `4f4a0d4`、`239a718`） |
| V-12｜通过（开发环境已验证）｜R-01 登录仅验证手机号 + 姓名 + PIN，后台调整教练分校/队伍或手机号后，登录、PIN 与历史成绩均保留｜`api/tests/test_auth_coach.py` + `api/tests/test_roster.py`（commit `4f4a0d4`、`e21b4ec`） |
| V-13｜通过（开发环境已验证）｜队长（`demo_team`）和分校长（`demo_branch`）查名单、查成绩、看板、导出均经 `services/scope.py` 强制过滤；改 URL 传其他分校/队伍返回空或 404，直接访问 `/admin/courses` 等受限路径显示「无权访问」且后台零越权请求｜T-05/T-06/T-17/T-18 验收全绿 + `api/tests/test_scope.py` + `web/tests/admin-base.spec.ts` #1 + `web/tests/admin-content.spec.ts` #4 |
| V-14｜通过（开发环境已验证）｜上传 1805 秒（>30 分钟）MP4 视频，服务端 `ffprobe` 判定超限，立即返回 `422 VIDEO_TOO_LONG` 并删除合并原片；1800.0 秒通过、1800.001 秒拒收｜T-09 验收 7/7 PASS + `api/tests/test_uploads.py`（8 passed，commit `4bf9e5b`） |
| V-15｜待人工/实机验收｜本地已实测真实 FFmpeg 720p/540p 两档 AES-128 加密 HLS 转码与后台 720p/540p 预览切换（T-10 8/8 PASS + `test_transcode.py` 9 passed + `admin-content.spec.ts` #2）；尚待在服务器上用 10–20 分钟真实滑行视频跑过夜转码、记录耗时并由人工确认 540p 画面可接受｜本地短片转码证据见 commit `ec43b0b`、`1978a6b`；真片实测待补 |
| V-16｜通过（开发环境已验证）｜发布视频前校验 720p/540p 两档 `index.m3u8` 均存在，事务提交成功后自动删除原片并置 `source_path = NULL`，发布后加密 HLS 仍可正常鉴权播放｜`api/tests/test_materials_admin.py`（10 passed，commit `622885c`）+ `web/tests/coach-learn.spec.ts` #4 |
| V-17｜通过（开发环境已验证）｜拖动超过已看位置立即弹回并提示「请先看完前面的内容」；`ratechange` 强制回 1 倍速；`visibilitychange` 切后台暂停播放并发送 `playing=false` 停止计时；刷新后从 `last_pos_sec` 续播；1 秒 50 次心跳增量不超过 1.2 秒｜T-12 验收 17/17 PASS + `api/tests/test_progress.py`（12 passed）+ `web/tests/coach-learn.spec.ts` #4（commit `3bfa841`、`239a718`） |
| V-18｜通过（开发环境已验证）｜资料未看完时课程页考试按钮禁用并提示剩余份数，直接调用开考接口返回 `409 MATERIALS_INCOMPLETE`；看完后新发资料也会回退 `learning`｜`api/tests/test_progress.py` + `api/tests/test_exam_start.py` + `web/tests/coach-learn.spec.ts` #2 |
| V-19｜通过（开发环境已验证）｜考试中途断网答 2 题进入内存去重队列并提示未同步，恢复联网后自动补交并发送 `reconnect`，刷新页面后答案与服务端校准剩余时间完整保留｜`web/tests/coach-exam.spec.ts` #1/#2（commit `104caa2`） |
| V-20｜通过（开发环境已验证）｜开考、取卷、逐题保存响应均走严格白名单 Pydantic 模型（`extra="forbid"`），响应 JSON、HTTP 头、日志全文零 `answer`/`analysis`/`correct` 键；前端考试模块零 `console.*` 输出｜T-15 验收 22/22 PASS + `api/tests/test_exam_start.py` + `web/tests/coach-exam.spec.ts`（commit `94927c1`、`104caa2`） |
| V-21｜通过（开发环境已验证）｜默认 `after_pass` 策略下考不及格：响应省略 `answer`/`analysis` 键，前端不出现正确答案，锁定考试进入 `relearning`，固化重学清单并可直接点击进入资料学习｜T-16 验收 42/42 PASS + `api/tests/test_exam_finish.py`（15 passed）+ `web/tests/coach-exam.spec.ts` #4 |
| V-22｜通过（开发环境已验证）｜完成重学后重考及格，状态变为已过关（`passed_at` 非空）；过关后再考不及格时 `passed_at` 保留、最高分 `best_pct` 不降、不触发重学｜T-16 验收 + `api/tests/test_exam_finish.py`（commit `e65a7c0`） |
| V-23｜通过（开发环境已验证）｜离开考试页超 5 秒（实测 4.9s 不计、5.1s 计 1 次）满 3 次自动以 `switch` 收卷并自动跳结果页；后台成绩详情完整展示切屏事件记录｜T-16 验收 + `api/tests/test_exam_finish.py` + `web/tests/coach-exam.spec.ts` #3 + `api/tests/test_exam_void.py` |
| V-24｜通过（开发环境已验证）｜管理员填写原因作废最近一场已交卷考试后，该场不计成绩、关联重学清单取消、教练恢复可考状态（`round` 还原、`stage=exam_ready`），无需重学；空原因被拒，分校长/队长返回 403｜T-17 验收 21/21 PASS + `api/tests/test_exam_void.py`（7 passed）+ `web/tests/admin-content.spec.ts` #4（commit `1209296`、`1978a6b`） |
| V-25｜通过（开发环境已验证）｜开考后无人访问等待超时，后台 30 秒扫描线程（固定独占连接 PostgreSQL 咨询锁，40 并发压测零锁泄漏）在 60 秒内自动以 `timeout` 收卷｜T-16 验收（65s 无人访问自动收卷 PASS）+ `api/tests/test_exam_finish.py`（commit `e65a7c0`） |
| V-26｜通过（开发环境已验证）｜缺及格线/抽题数/时长/范围/资料/题数等 7 种阻断原因均拒绝发布并返回中文阻断与跳转；已发布课程下架类别最后一份资料或停用题目致不足抽题数一律回滚返回 `409 COURSE_RULE_VIOLATED`｜T-08/T-11/T-13 验收全绿 + `test_course_rules.py` + `test_materials_admin.py` + `test_questions.py` + `web/tests/admin-base.spec.ts` #3 |
| V-27｜待人工/原卷验收｜离线转换工具 `tools/docx2xlsx/convert.py` 已实现单板末尾字母、双板红字跨选项检测、缺字母/缺题号补全、D-01 三道冲突题备注与 `report.md` 输出并通过 8/8 合成 `.docx` 单测（含 71 题计数脚本兼容校验）；因尚未放入两份原始 Word 试卷（`data/input/*.docx`），按红线未伪造题目｜`tools/docx2xlsx/test_convert.py` 8 passed（commit `bd71751`）；待放入原卷执行转换并交出题老师核对 `report.md` |
| V-28｜通过（开发环境已验证）｜导出未达标名单（默认脱敏 `138****1234`，防公式注入，仅管理员可勾选导出完整手机号，队长/分校长传 `full_phone=true` 返回 `403 FORBIDDEN`），每次导出写入 `export.download` 审计日志且审计表不含明文手机号｜T-18 验收 12/12 PASS + `api/tests/test_stats.py`（5 passed，commit `6d941bf`）+ `web/tests/admin-content.spec.ts` #4 |

---

## 3. 运维（V-40 至 V-44）与 T-03 真机验证

| 编号｜状态｜实际结果｜证据 |
|---|
| T-03｜待真机验收｜独立加密 HLS 验证程序 `spikes/hls/` 已完成（FFmpeg 8.0.1 两档转码、Cookie 鉴权 `/api/hls/keys/1` 401/200、本地 `hls.js@1.7.5` + 原生回退与事件面板，commit `a526dc6`）；尚待人工用真机 iPhone（Safari + 微信）与安卓（Chrome + 微信）按 `spikes/hls/README.md` 实测并填写 `spikes/hls/RESULT.md`｜本地 401/200/Range 校验通过；`spikes/hls/RESULT.md` 未伪造 |
| V-40｜待实机验收｜NSSM 自动启动服务与任务计划脚本文档已完备（`scripts/install-api.ps1`、`scripts/install-tasks.ps1`），待在 Windows Server 2022 上重启不登录桌面验证 2 分钟内 `/api/health` 返回 200｜commit `2414e7a`；待服务器实测 |
| V-41｜通过（本地 PG 已验证，待服务器复测）｜本地执行 `pg_dump -Fc`（`wanlong_dev`）→ `pg_restore` 到新建库 `wanlong_restore_check`，全部 20 张业务表行数逐一比对完全一致；服务器侧 `scripts/backup.ps1` + `scripts/restore.ps1 -Latest -TargetDb wanlong_restore_check` 待在 Server 2022 上复测｜本地输出 `RESTORE_VERIFY_PASS (20/20 tables matched)`；commit `2414e7a` |
| V-42｜待实机验收｜300 次交卷并发压测（P95 < 800 ms、0 失败）需在目标 Windows Server 2022（2 vCPU / 4 GB RAM、2 uvicorn workers）本机环境使用虚构教练执行｜待服务器实测 |
| V-43｜待实机验收｜播放 720p 视频同时运行 1 路低优先级转码（`BELOW_NORMAL_PRIORITY_CLASS`）时可用内存 > 400 MB，需在目标 Windows Server 2022 实机观测｜待服务器实测 |
| V-44｜待实机验收｜所有脚本与文档均强制仅绑定 `127.0.0.1`（8080/8000/5432）且不开防火墙端口；需在目标服务器部署后从另一台电脑实测确认三个端口全部连不上｜静态审计零 `0.0.0.0`/`*`（commit `2414e7a`）；待跨机实测 |

---

## 4. 独立验收拦截与修复记录

项目全程执行「实现 Worker + 独立验收 Worker」分离审查，以下缺陷均在入库前被独立验收拦截、修复并复验通过：

| 对应工单 | 发现现象 | 修复内容 | 修复提交 | 复测结果 |
|---|---|---|---|---|
| T-01 | 多行 `X-Forwarded-For` 请求头时 `headers.get()` 仅取首行，可绕过 R-48 真实 IP 解析 | `api/app/deps.py` 改用 `headers.getlist("x-forwarded-for")` 合并后取最右段，加固方括号 IPv6 端口校验并补回归测试 | `6e31d31` | 复验 PASS（16 passed + 4/4 `lib.sh`） |
| T-16 | `sweeper.py` 使用 `Session.rollback()` 会将连接归还 `QueuePool`，导致 PostgreSQL 会话级咨询锁泄漏 | `api/app/services/sweeper.py` 改为 `with engine.connect() as lock_conn:` 独占固定连接，解锁失败调用 `invalidate()`，补并发池回归测试 | `e65a7c0` | 复验 PASS（15 passed + 40 并发压测零锁泄漏） |
| T-15/T-17 | `api/tests/test_exam_start.py` 中快照不可变测试随机抽到多选题时写入单元素答案触发 `answer_count_ck` | 根据题型写入合法答案数组，消除随机脆弱性 | `2f8d663` | 复验 PASS（全量 174 passed 稳定） |
| T-23 | Windows PowerShell 5.1 下 `cleanup.ps1` 中 `$ErrorActionPreference='Stop'` 叠加 `2>&1` 遇 stderr 警告即异常中止；`deploy.ps1` 紧急回退指引遗漏 `-RestoreRole wanlong_app`；`restore.ps1` `-c` 传双引号隐患 | `cleanup.ps1` 包裹 `Continue` 块；`deploy.ps1` 补全 `-RestoreRole wanlong_app -SkipRowCountCompare`；`restore.ps1` 改为小写校验与 stdin `-f '-'` 管道；`install-iis.ps1` 改为 `APPHOST` 后置写入 | `2414e7a` | 复验 PASS（静态/XML/AST/BOM/CRLF 全绿） |

---

## 5. 待拍板事项清单（D-01 至 D-07）

以下事项均遵守红线**未替业务方拍板**，当前状态均为「**仍未定**」，系统按 `handoff/02-SPEC/rules.md` 的「现在怎么做」实现，拍板后直接在后台改配置或审题即可，无需改代码：

| 编号 | 事项 | 当前结论 | 决定人 | 当前系统行为 | 受影响而暂不能发布的课程 |
|---|---|---|---|---|---|
| D-01 | 3 道跨卷冲突题答案（儿童教学法、教学循环「实践」、张三学习偏好） | 仍未定 | 出题老师 | T-14 按双板导入并备注冲突，T-13 入库为「待审核」，待老师确认后启用 | 正式单板课、双板课（启用冲突题前） |
| D-02 | 及格线百分比、每门课抽题数、考试时长 | 仍未定 | 培训负责人 | 均不设默认值，未填写时发布校验拦截（`NO_PASS_PCT`/`NO_DRAW_COUNT`/`NO_DURATION`） | 全部正式课程（未填前不可发布） |
| D-03 | 「教学理论」是否拆小类 | 仍未定 | 培训负责人 | T-14 默认归「教学理论」；后台支持按课新增/调整类别 | 批量上传资料前需定 |
| D-04 | 未及格是否公布正确答案 | 仍未定 | 培训负责人 | 默认 `after_pass`（及格后公布），可按课程切换为 `on_fail` | 课程发布前确认即可 |
| D-05 | 单板课、双板课必修范围；办公室、巡逻队、培训中心是否要考 | 仍未定 | 培训负责人 | 不预设必修范围，未设范围不可发布（`NO_TARGET`） | 全部正式课程（未填前不可发布） |
| D-06 | 正式考核是否仍只做同盘备份 | 仍未定 | 项目负责人 | 按 v7 仅本机 `D:\backup`，`docs/recovery.md` 已标明整盘损坏风险 | 正式上线前确认 |
| D-07 | 是否允许倍速播放 | 仍未定 | 培训负责人 | 不提供倍速，播放器与服务端心跳按 1 倍速严格控制 | 教练试用前确认 |

---

## 6. 逐单交付与自动化验证索引

| 工单 | 提交哈希 | 状态 | 自动化验收摘要 |
|---|---|---|---|
| T-01 | `6e31d31` | 已通过独立验收 | 4/4 `lib.sh` + 16 pytest + `npm ci && npm run build` |
| T-02 | `b615975` | 已通过独立验收 | 3/3 `lib.sh` + `SCHEMA_CHECK_PASS` + 25 pytest |
| T-03 | `a526dc6` | 验证程序已验收，待真机实测 | 本地 401/200/FFmpeg 8.0.1 验证通过；待真机补写 `spikes/hls/RESULT.md` |
| T-04 | `4f4a0d4` | 已通过独立验收 | 19/19 `lib.sh` + 22 `test_auth_coach.py` |
| T-05 | `a3fc14a` | 已通过独立验收 | 11/11 `lib.sh` + 8 `test_scope.py` |
| T-06 | `e21b4ec` | 已通过独立验收 | 11/11 `lib.sh` + 11 `test_roster.py` |
| T-07 | `7b6a293` | 已通过独立验收 | 10/10 `lib.sh` + 9 `test_pins.py` |
| T-08 | `df7938d` | 已通过独立验收 | 15/15 `lib.sh` + 10 `test_course_rules.py` |
| T-09 | `4bf9e5b` | 已通过独立验收 | 7/7 `lib.sh` + 8 `test_uploads.py` |
| T-10 | `ec43b0b` | 已通过独立验收 | 8/8 `lib.sh` + 9 `test_transcode.py` |
| T-11 | `622885c` | 已通过独立验收 | 6/6 `lib.sh` + 10 `test_materials_admin.py` |
| T-12 | `3bfa841` | 已通过独立验收 | 17/17 `lib.sh` + 12 `test_progress.py` |
| T-13 | `546e0ca` | 已通过独立验收 | 10/10 `lib.sh` + 11 `test_questions.py` |
| T-14 | `bd71751` | 离线工具已验收，待放入原卷 | 8/8 合成 `.docx` 单测 PASS；待放入两份原卷跑真卷转换 |
| T-15 | `94927c1` | 已通过独立验收 | 22/22 `lib.sh` + 12 `test_exam_start.py`（`2f8d663` 消除随机脆弱性） |
| T-16 | `e65a7c0` | 已通过独立验收 | 42/42 `lib.sh`（含 65s 无人访问收卷）+ 15 `test_exam_finish.py` |
| T-17 | `1209296` | 已通过独立验收 | 21/21 `lib.sh` + 7 `test_exam_void.py` |
| T-18 | `6d941bf` | 已通过独立验收 | 12/12 `lib.sh` + 5 `test_stats.py` |
| T-19 | `239a718` | 已通过独立验收 | 4/4 Playwright `coach-learn.spec.ts`（390×844）+ 零外链 |
| T-20 | `104caa2` | 已通过独立验收 | 4/4 Playwright `coach-exam.spec.ts`（390×844）+ 零 `console.*` + 零外链 |
| T-21 | `1e268ed` | 已通过独立验收 | 3/3 Playwright `admin-base.spec.ts`（1280×800）+ 零外链 |
| T-22 | `1978a6b` | 已通过独立验收 | 4/4 Playwright `admin-content.spec.ts`（1280×800）+ 零外链 |
| T-23 | `2414e7a` | 脚本与文档已验收，待服务器实机部署 | 7 份 PS5.1 脚本 + `iis-web.config` + 2 份运维文档 + 本地 20 表恢复演练 PASS |

---

## 7. 交付前确认（`99-verify.md` §4）

- [x] D-01 至 D-07 的结论或「仍未定」已写入 `docs/acceptance.md`
- [ ] 3 个密钥（`PHONE_HMAC_KEY`、`DATA_ENC_KEY`、`PIN_PEPPER`）已另存到服务器以外的安全位置（待服务器部署时由管理员完成）
- [ ] 正式库中没有演示账号和演示课程（待服务器部署建正式库后复核）
- [ ] 制作人已确认保留全部视频母版（待正式视频发布前确认）
