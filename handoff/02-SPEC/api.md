# 接口规格

## 1. 通用约定

- 前缀 `/api`。除文件上传下载外，请求与响应均为 JSON（UTF-8）。
- 新建资源的 POST 返回 201，其余成功请求返回 200。
- 时间为带时区的 ISO 8601，例如 `2026-12-20T02:00:00Z`。文中的 id 均为整数，导入批次和上传任务用 UUID。
- 认证用 Cookie：教练 `wl_coach`，后台 `wl_admin`，两者互不通用。属性 `HttpOnly; SameSite=Lax; Path=/`，`Secure` 由配置 `COOKIE_SECURE` 控制（本期为 false，上 HTTPS 后必须为 true）。
- 所有 POST、PUT、PATCH、DELETE 必须带请求头 `X-Requested-With: wanlong`，否则 `403 CSRF_REJECTED`。
- 列表统一用 `?page=1&page_size=20`（最大 100），返回 `{"items":[…],"total":123,"page":1,"page_size":20}`。
- 角色缩写：**C** 教练，**A** 管理员，**B** 分校长，**T** 队长。B、T 的结果一律按 R-08 过滤；按 id 访问范围外的对象返回 `404 NOT_FOUND`，不暴露对象存在。
- 写操作成功后，第 7 节列出的动作必须写审计日志，与业务写入在同一事务。

错误格式固定为：

```json
{"error": {"code": "VALIDATION_FAILED", "message": "给用户看的中文", "details": {}}}
```

### 错误码

| HTTP | code | 含义 |
|---|---|---|
| 400 | VALIDATION_FAILED | 参数格式不对；`details.fields` 给出字段与原因（FastAPI 默认的 422 要改写成这个） |
| 401 | AUTH_REQUIRED | 未登录或会话过期 |
| 401 | SESSION_REPLACED | 已在其他设备登录（R-06） |
| 401 | AUTH_FAILED | 登录信息不对。手机号不存在、姓名不符、PIN 错误、已停用都返回同一提示 |
| 403 | PIN_CHANGE_REQUIRED | 须先修改初始 PIN |
| 403 | PASSWORD_CHANGE_REQUIRED | 后台账号须先修改初始密码 |
| 403 | FORBIDDEN | 角色无权限 |
| 403 | CSRF_REJECTED | 缺少自定义请求头 |
| 404 | NOT_FOUND | 不存在或不在范围内 |
| 409 | INVALID_STATE | 状态不允许，见 `states.md` |
| 409 | MATERIALS_INCOMPLETE | 资料未看完；`details.material_ids` |
| 409 | EXAM_CLOSED | 考试已交卷或已到时；客户端应跳到结果页 |
| 409 | PLAY_SUPERSEDED | 已在别处打开其他资料（R-23） |
| 409 | COURSE_RULE_VIOLATED | 违反 R-45；`details.reasons` 为原因代码数组，见第 5 节 |
| 409 | DUPLICATE | 名称或账号重复 |
| 409 | IN_USE | 被引用，不能删除 |
| 413 | FILE_TOO_LARGE | 文件超过限制 |
| 422 | VIDEO_TOO_LONG | 视频超过 30 分钟；`details.duration_sec` |
| 422 | VIDEO_INVALID | 不是可读取的 mp4，或没有视频轨 |
| 422 | IMPORT_BLOCKED | 预检有阻断错误，不能提交 |
| 422 | DRAW_COUNT_EXCEEDED | 抽题数超过启用题数；`details.max` |
| 422 | REVIEW_ONE_BY_ONE | 多选题只能逐题通过（R-28） |
| 423 | ACCOUNT_LOCKED | 已锁定；`details.retry_after_sec` |
| 429 | RATE_LIMITED | 请求过于频繁；`details.retry_after_sec` |
| 507 | STORAGE_LOW | 磁盘空间不足（R-17） |

## 2. 登录

| 方法与路径 | 角色 | 请求 | 成功响应 | 专有错误 |
|---|---|---|---|---|
| GET `/api/health` | 无 | — | `{"status":"ok","db":"ok","version":"…"}`；数据库不通返回 503 | — |
| POST `/api/auth/coach/login` | 无 | `{phone, name, pin, device_id}` | `{coach:{id,name,branch,team}, must_change_pin}` + Cookie | AUTH_FAILED、ACCOUNT_LOCKED、RATE_LIMITED |
| POST `/api/auth/coach/pin` | C | `{old_pin, new_pin}` | `{ok:true}`，当前会话保留 | AUTH_FAILED、VALIDATION_FAILED |
| POST `/api/auth/coach/logout` | C | — | `{ok:true}` | — |
| POST `/api/auth/admin/login` | 无 | `{username, password}` | `{user:{id,display_name,role,scope_branch,scope_team}, must_change_password}` + Cookie | 同上 |
| POST `/api/auth/admin/password` | A B T | `{old_password, new_password}`，新密码至少 10 位 | `{ok:true}`，其他会话失效 | AUTH_FAILED |
| POST `/api/auth/admin/logout` | A B T | — | `{ok:true}` | — |
| GET `/api/me` | C | — | `{coach:{id,name,branch,team}, must_change_pin, open_exam_id}` | — |
| GET `/api/admin/me` | A B T | — | 同后台登录响应 | — |

`device_id` 由前端首次打开时随机生成并存本地，只用于记录。

## 3. 教练端：学习

| 方法与路径 | 请求 | 成功响应 | 专有错误 |
|---|---|---|---|
| GET `/api/courses` | — | `{items:[{id,name,stage,passed,best_pct,round,done_count,required_count}]}`，只含必修且已发布 | — |
| GET `/api/courses/{id}` | — | 上面字段加 `{draw_count,duration_min,pass_pct,materials:[{id,title,type,category,duration_sec,required,completed,last_pos_sec}]}` | — |
| GET `/api/materials/{id}` | — | `{id,title,type,duration_sec,body_html?}` | — |
| POST `/api/materials/{id}/open` | — | `{play_nonce, round, resume_pos_sec, max_pos_sec, completed, hls_url?, quality?, beat_interval_sec:10}` | — |
| POST `/api/materials/{id}/heartbeat` | `{play_nonce, position_sec, playing}` | `{accepted_pos_sec, max_pos_sec, completed, course_stage}` | PLAY_SUPERSEDED |
| POST `/api/materials/{id}/doc-complete` | `{play_nonce, reached_bottom:true}` | `{completed, remaining_sec, course_stage}`，停留不足时 `completed=false` | PLAY_SUPERSEDED |
| GET `/api/hls/keys/{material_id}` | — | 16 字节二进制，`Cache-Control: no-store`；C 须为该课程必修者，或者是 A | 未登录返回 401 |

- `required`：首轮指全部已发布资料，重学轮指本轮清单内的资料。
- `open` 会生成新的 `play_nonce` 写入会话，建立当轮 `progress` 行，并清空 `last_beat_at`。图文的停留时长从本次 `open` 起算。
- 心跳计算（R-22）：

```
elapsed  = last_beat_at 非空 ? min(now - last_beat_at, 60) : 0
grace    = min(2, elapsed * 0.2)                       -- 容差随时间累积，频繁发心跳得不到好处
allowed  = min(duration, max_pos + elapsed + grace)
accepted = min(position_sec, allowed)
max_pos  = max(max_pos, accepted)
last_beat_at = playing ? now : NULL
completed_at = 首次满足 max_pos >= duration * required_pct / 100 的时间
```

  客户端必须在开始播放、暂停、播放结束时各发一次心跳，否则首尾几秒计不上。服务端按会话串行处理心跳。
- 已过关或已看完的资料可以再次打开回看，不改变已完成状态。
- `hls_url` 形如 `/hls/{课程ID}/{32 位随机}/720p/index.m3u8`，由 IIS 直接提供；清晰度按 R-18 选择。

## 4. 教练端：考试

| 方法与路径 | 请求 | 成功响应 | 专有错误 |
|---|---|---|---|
| POST `/api/courses/{id}/exams` | — | 201 新建；已有进行中的同课程考试则 200 返回原场次。内容同下一行 | INVALID_STATE、MATERIALS_INCOMPLETE |
| GET `/api/exams/{id}` | — | `{id,course_id,course_name,attempt_no,server_now,deadline_at,leave_count,items:[{seq,type,stem,options:[{key,text}],chosen}]}` | EXAM_CLOSED |
| PUT `/api/exams/{id}/items/{seq}` | `{chosen:["A","C"]}`，空数组 = 清除作答 | `{saved:true, answered_count}` | EXAM_CLOSED、VALIDATION_FAILED |
| POST `/api/exams/{id}/events` | `{type:"leave"｜"return"｜"reconnect"}` | `{leave_count, closed}` | EXAM_CLOSED |
| POST `/api/exams/{id}/submit` | — | 同结果接口；重复提交返回同一结果 | — |
| GET `/api/exams/{id}/result` | — | 见下 | 进行中返回 INVALID_STATE |
| GET `/api/courses/{id}/exams` | — | `{items:[{id,attempt_no,submitted_at,score_pct,passed,submit_reason,voided}]}` | — |

- 另一门课程有进行中的考试时，开考返回 `409 INVALID_STATE`，`details.open_exam_id` 给出那一场。
- `options` 已按快照乱序，`key` 为原始选项键；界面按显示顺序标 A、B、C，提交时用 `key`。
- `events` 的 `leave` 用 `fetch(..., {keepalive:true})` 发送，不要用 `navigator.sendBeacon`，后者带不了自定义请求头。连续两个 `leave` 只认第一个；没有 `leave` 的 `return` 忽略。
- 结果响应：

```json
{
  "id": 1, "course_id": 1, "attempt_no": 2, "submitted_at": "…", "submit_reason": "manual",
  "correct_count": 14, "total_count": 18, "points": 28, "full_points": 36,
  "score_pct": 77.78, "pass_pct": 80, "passed": false, "voided": false, "answers_revealed": false,
  "items": [{"seq": 1, "stem": "…", "type": "single", "options": [], "chosen": ["A"], "correct": false}],
  "relearn": [{"material_id": 3, "title": "…", "category": "教学理论", "completed": false}]
}
```

  `answers_revealed=true` 时，每题另有 `answer` 和 `analysis`。**为 false 时不得返回这两个键**，不能返回后靠前端隐藏。

## 5. 后台：课程、资料、题库（仅 A）

| 方法与路径 | 请求 | 成功响应 | 专有错误 |
|---|---|---|---|
| GET / PUT `/api/admin/settings` | `{default_pass_pct}` | 同请求体 | COURSE_RULE_VIOLATED（清空全局线会使已发布课程失去及格线时） |
| GET / POST `/api/admin/courses` | `{name, sort?}` | 课程对象；新建时自动建 3 个类别 | DUPLICATE |
| GET / PATCH `/api/admin/courses/{id}` | `name,sort,pass_pct,draw_count,duration_min,relearn_mode,reveal_policy` | 课程对象加 `{active_question_count, effective_pass_pct, publish_blockers:[…], warnings:[…]}` | DRAW_COUNT_EXCEEDED、COURSE_RULE_VIOLATED |
| POST `/api/admin/courses/{id}/publish`、`/unpublish` | — | 课程对象。下线不影响进行中的考试 | COURSE_RULE_VIOLATED |
| PUT `/api/admin/courses/{id}/targets` | `{targets:[{branch,team,board}]}` 整体替换 | `{targets, matched_coach_count}`，人数只算可登录者 | COURSE_RULE_VIOLATED |
| GET / POST `/api/admin/courses/{id}/categories` | `{name, sort?}` | 类别对象加 `{material_count, question_count}` | DUPLICATE |
| PATCH / DELETE `/api/admin/categories/{id}` | `{name, sort, active}` | 类别对象 | IN_USE |
| POST `/api/admin/uploads` | `{course_id, category_id, title, filename, size_bytes}` | `{id, chunk_size, received:[]}` | STORAGE_LOW、FILE_TOO_LARGE（上限 8 GB） |
| GET `/api/admin/uploads/{id}` | — | `{id,status,chunk_size,received:[0,1],material_id,reject_code}` | — |
| PUT `/api/admin/uploads/{id}/chunks/{n}` | 二进制，从 0 编号，可重复上传 | `{received_count}` | VALIDATION_FAILED（大小不符） |
| POST `/api/admin/uploads/{id}/complete` | — | `{material_id, duration_sec}`，资料进入 queued | VIDEO_TOO_LONG、VIDEO_INVALID |
| GET `/api/admin/materials` | 筛选 `course_id, category_id, status` | 列表，含 `{job:{status,attempt,error}}` | — |
| POST `/api/admin/materials` | 图文 `{course_id, category_id, title, body_html, min_stay_sec?}` | 资料对象 | — |
| PATCH `/api/admin/materials/{id}` | `title,sort,category_id,required_pct,min_stay_sec,body_html` | 资料对象 | COURSE_RULE_VIOLATED |
| POST `/api/admin/materials/{id}/publish`、`/archive`、`/retry` | — | 资料对象 | INVALID_STATE、COURSE_RULE_VIOLATED |
| GET `/api/admin/materials/{id}/preview` | `?quality=720p` 或 `540p` | `{hls_url}` | INVALID_STATE |
| POST `/api/admin/images` | 单张 jpg、png、webp，≤ 5 MB | `{url}` | FILE_TOO_LARGE |
| GET `/api/admin/questions` | 筛选 `course_id, category_id, type, status, q` | 列表 | — |
| PATCH `/api/admin/questions/{id}` | `type,stem,options,answer,analysis,category_id,note` | 题目对象 | COURSE_RULE_VIOLATED |
| POST `/api/admin/questions/approve` | `{ids:[…]}`，含多选题时只能传 1 个 id | `{approved}` | REVIEW_ONE_BY_ONE |
| POST `/api/admin/questions/deactivate`、`/activate` | `{ids:[…]}` | `{changed}` | COURSE_RULE_VIOLATED、INVALID_STATE |

`publish_blockers` 与 `reasons` 的取值：`NO_PASS_PCT`、`NO_DRAW_COUNT`、`NO_DURATION`、`NOT_ENOUGH_QUESTIONS`、`NO_MATERIAL`、`CATEGORY_WITHOUT_MATERIAL`、`NO_TARGET`。
`warnings` 的取值：`DRAW_OVER_HALF`（R-31）。

## 6. 后台：名单、导入、账号、成绩

| 方法与路径 | 角色 | 请求 | 成功响应 | 专有错误 |
|---|---|---|---|---|
| GET `/api/admin/coaches` | A B T | 筛选 `branch,team,board,status,login_state,q` | 列表，手机号脱敏；`login_state`：`ok`、`no_phone`、`disabled`、`no_pin` | — |
| PATCH `/api/admin/coaches/{id}` | A | `{phone?, status?, board?, team?, branch?}` | 教练对象 | DUPLICATE |
| POST `/api/admin/coaches/{id}/reset-pin` | A | — | `{initial_pin}`，只返回这一次 | INVALID_STATE（不可登录者） |
| POST `/api/admin/coaches/initial-pins` | A | `{branch?, team?}` | xlsx 下载，见 R-04 | — |
| POST `/api/admin/imports/roster` | A | multipart `file`（xlsx，≤ 10 MB） | `{id, report}` | VALIDATION_FAILED |
| POST `/api/admin/imports/questions` | A | multipart `file` | `{id, report}` | VALIDATION_FAILED |
| GET `/api/admin/imports/{id}` | A | — | `{id, kind, status, report}` | — |
| POST `/api/admin/imports/{id}/commit` | A | 花名册 `{mode:"replace"｜"update", include_test_rows:false}`；题库 `{}` | `{created, updated, disabled, skipped}` | IMPORT_BLOCKED、INVALID_STATE |
| GET `/api/admin/templates/questions.xlsx` | A | — | 题库模板 | — |
| GET / POST `/api/admin/users` | A | `{username, display_name, role, scope_branch, scope_team}` | 账号对象；新建时返回一次性 `initial_password` | DUPLICATE |
| PATCH `/api/admin/users/{id}` | A | `display_name,active,scope_branch,scope_team` | 账号对象；不能停用自己，至少保留 1 个启用的管理员 | INVALID_STATE |
| POST `/api/admin/users/{id}/reset-password` | A | — | `{initial_password}` | — |
| GET `/api/admin/dashboard` | A B T | `?course_id` | `{coach_count, learning_rate, pass_rate, relearning_count, active_7d}` | — |
| GET `/api/admin/exams` | A B T | 筛选 `course_id,branch,team,passed,voided,from,to,q` | 列表 | — |
| GET `/api/admin/exams/{id}` | A B T | — | 结果接口的全部字段（含答案）加 `events` | — |
| POST `/api/admin/exams/{id}/void` | A | `{reason}` | 考试对象 | INVALID_STATE |
| GET `/api/admin/unqualified` | A B T | `?course_id`（必填）加范围筛选 | `[{coach_id,name,phone_masked,branch,team,stage,best_pct,attempts}]` 分页 | — |
| GET `/api/admin/export/coaches.xlsx`、`/exams.xlsx`、`/unqualified.xlsx` | A B T | 同列表筛选；`full_phone=true` 仅 A | xlsx | FORBIDDEN |
| GET `/api/admin/audit-logs` | A | 筛选 `action,actor_id,from,to` | 列表 | — |

**看板口径**：分母 `coach_count` = 范围内可登录且有该课程必修的教练（不选课程则为至少有一门必修的人）。`learning_rate` = 已完成首轮学习的人数占比；`pass_rate` = 已过关人数占比；不选课程时，两者都按「人 × 课程」计算。`relearning_count` = 处于 relearning 的人数；`active_7d` = 近 7 天有心跳或交卷的人数。

**预检报告**：

```json
{"total": 422, "blocking": [{"row": 5, "code": "PHONE_DUPLICATE", "message": "与第 9 行手机号重复"}],
 "warnings": [{"row": 12, "code": "NO_PHONE", "message": "无手机号，导入后不可登录"}],
 "summary": {"importable": 413, "NO_PHONE": 12, "TEST_ROW": 9}, "board_values": {"单板": 100}}
```

花名册代码：阻断 `HEADER_MISSING`、`PHONE_INVALID`、`PHONE_DUPLICATE`、`REQUIRED_EMPTY`、`STATUS_UNKNOWN`；警告 `NO_PHONE`、`TEST_ROW`、`BOARD_UNKNOWN`。`message` 里不出现完整手机号。
题库代码：阻断 `HEADER_MISSING`、`COURSE_NOT_FOUND`、`CATEGORY_NOT_FOUND`、`TYPE_INVALID`、`ANSWER_INVALID`、`OPTIONS_INVALID`、`REQUIRED_EMPTY`、`SOURCE_REF_DUPLICATE`；警告 `STEM_DUPLICATE`、`CROSS_COURSE_CONFLICT`（R-27）。

**花名册取值映射**：状态「在岗可约」→ active，「请假」→ leave，「停用」→ disabled，其他值报 `STATUS_UNKNOWN`。板型含「双修」，或同时含「单」和「双板」→ both；只含「单」→ snowboard；只含「双」→ ski；其余为空并报 `BOARD_UNKNOWN`。板型的实际取值没有实测过，以预检报告的 `board_values` 为准，对不上就停下来问。

**题库 Excel 模板**（工作表名「题库」，第 1 行表头）：

| 列 | 必填 | 要求 |
|---|---|---|
| 课程名称 | 是 | 与已有课程名完全一致 |
| 题型 | 是 | 单选、多选、判断 |
| 题干 | 是 | 纯文本 |
| 选项A … 选项F | 单选、多选至少 2 项 | 必须从 A 起连续填写；判断题留空 |
| 答案 | 是 | 单选 `A`，多选 `ACD`，判断 `对` 或 `错` |
| 类别 | 是 | 该课程已有且启用的类别 |
| 解析 | 否 | |
| 来源题号 | 否 | 如 `双板-多选-12`，同课程内唯一 |
| 备注 | 否 | 例如答案冲突说明 |

**所有导出文件**：首行写「导出人、导出时间、范围」。以 `=`、`+`、`-`、`@` 开头的文本单元格必须按纯文本写入，防止公式注入。

## 7. 必须审计的动作

`admin.login`、`admin.login_failed`、`admin.password_change`、`coach.pin_reset`、`coach.initial_pins_export`、`coach.update`、`import.commit`、`settings.update`、`course.create`、`course.update`、`course.publish`、`course.unpublish`、`course.targets_update`、`category.create`、`category.update`、`category.delete`、`material.create`、`material.update`、`material.publish`、`material.archive`、`question.update`、`question.approve`、`question.activate`、`question.deactivate`、`exam.void`、`user.create`、`user.update`、`user.password_reset`、`export.download`（detail 记录筛选条件、行数、是否完整号码）。

`detail` 至少包含对象名称（账号名、课程名、资料标题等）；修改类动作还要记录改动的字段与前后值，敏感字段除外。
