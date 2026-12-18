# 状态流转

状态只能按下表变化。表外的变化一律返回 `409 INVALID_STATE`。每次变化都在一个事务内完成，先对相关行 `SELECT … FOR UPDATE`。

## 1. 教练 × 课程（`coach_courses.stage`）

教练第一次打开必修课程时建行：`round=1, stage=learning`。

| 从 | 触发 | 到 | 同时做什么 |
|---|---|---|---|
| learning | 本轮要求的资料全部看完（R-24） | exam_ready | — |
| relearning | 本轮重学清单全部完成 | exam_ready | — |
| exam_ready | 开考，校验通过 | in_exam | 建 `exams` 和 `exam_items` |
| exam_ready | 开考，首轮有未看完的新资料且未过关 | learning | 返回 `409 MATERIALS_INCOMPLETE` |
| in_exam | 交卷且及格 | exam_ready | 写 `passed_at`（已有则不改），更新 `best_pct` |
| in_exam | 交卷未及格，此前**已**过关 | exam_ready | 更新 `best_pct`，不产生重学 |
| in_exam | 交卷未及格，此前**未**过关 | relearning | `round+1`，写 `relearn_tasks`，更新 `best_pct` |
| relearning 或 exam_ready | 最近一场被作废（R-38） | exam_ready | 见第 2 节 |

界面显示的「已过关」= `passed_at` 非空，与 `stage` 无关。

## 2. 考试（`exams`）

| 状态 | 判断方式 |
|---|---|
| 进行中 | `submitted_at` 为空且 `now() < deadline_at` |
| 已到时、待收卷 | `submitted_at` 为空且 `now() >= deadline_at` |
| 已交卷 | `submitted_at` 非空且 `voided_at` 为空 |
| 已作废 | `voided_at` 非空 |

**收卷**（manual、timeout、switch 共用同一个函数，必须幂等）：

1. 锁 `coach_courses` 行，再锁 `exams` 行。所有流程都按这个顺序加锁，避免死锁。
2. `submitted_at` 已有值则直接返回现有结果。
3. 逐题写 `correct`，未答算错；写五个交卷字段。`timeout` 时 `submitted_at = deadline_at`。
4. 按第 1 节更新 `coach_courses`；需要时写 `relearn_tasks`。
5. 提交事务。

**到点收卷**有两条路径：访问到该考试时顺带收；API 进程内每 30 秒扫描一次，用 `pg_try_advisory_lock` 保证两个 worker 只有一个在扫。

**作废**：只能作废该教练该课程 `attempt_no` 最大且已交卷、未作废的一场；教练当前在考试中则拒绝。步骤：

1. 写 `voided_at`、`voided_by`、`void_reason`。
2. 该场产生的 `relearn_tasks` 写 `cancelled_at`。
3. `coach_courses.round` 恢复为该场的 `round`，`stage=exam_ready`。
4. 用剩余未作废场次重算 `best_pct` 和 `passed_at`（取最早一场及格的 `submitted_at`，没有则为空）。
5. 若该场之后在下一轮已有 `progress`，保留不删；下次再进入同一轮次时，先把该轮清单内资料的 `progress` 归零重来。

## 3. 资料（`materials.status`）

| 从 | 触发 | 到 |
|---|---|---|
| （新建视频） | 上传完成且校验通过 | queued |
| queued | worker 领取 | transcoding |
| transcoding | 成功 | ready |
| transcoding | 失败且 `attempt < 3` | queued |
| transcoding | 失败且 `attempt = 3` | failed |
| failed | 管理员点重试 | queued（新建任务） |
| （新建图文） | 保存 | ready |
| ready | 管理员发布 | published（视频同时删除原片） |
| published | 管理员下架（满足 R-45） | archived |
| archived | 管理员重新发布 | published |

worker 启动时，把 `heartbeat_at` 超过 10 分钟没更新的 `running` 任务按失败处理，避免断电后卡死。

## 4. 题目（`questions.status`）

`pending_review → active`（审核）、`active → inactive`（停用，须满足 R-45）、`inactive → active`（重新启用）、`active/inactive → pending_review`（改动内容，R-29；课程已发布时同样受 R-45 约束）。
