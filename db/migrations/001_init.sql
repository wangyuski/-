-- 万龙滑雪学校 教练知识库与考试系统 · 建表脚本（PostgreSQL 16）
-- 执行：psql -v ON_ERROR_STOP=1 -d wanlong -f data-model.sql
-- 规则编号 R-xx 见 rules.md。时间一律 timestamptz，库内存 UTC，界面按 Asia/Shanghai 显示。
-- 共 20 张表。手机号、AES 密钥、导入原始数据由应用层 AES-256-GCM 加密后写入 bytea，不使用 pgcrypto，
-- 避免密钥随 SQL 语句进入数据库日志。

BEGIN;

-- ========== 1. 人员与登录 ==========

CREATE TABLE coaches (
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  staff_no         text,                              -- 花名册 A 编号
  name             text NOT NULL CHECK (btrim(name) <> ''),
  phone_hmac       bytea UNIQUE,                      -- HMAC-SHA256(手机号)；无手机号为 NULL，不可登录（R-03）
  phone_enc        bytea,
  phone_last4      char(4),
  branch           text NOT NULL,                     -- K 分校
  team             text,                              -- L 队伍，可空，界面显示「无」
  board_raw        text,                              -- E 板型原文
  board            text CHECK (board IN ('snowboard','ski','both')),  -- 归一化板型；无法识别为 NULL
  grade            text,                              -- F 计提等级，仅存档
  duty             text,                              -- O 职务，仅存档
  status           text NOT NULL DEFAULT 'active' CHECK (status IN ('active','leave','disabled')),
  pin_hash         text,                              -- Argon2id；NULL = 还没有生成初始 PIN
  pin_must_change  boolean NOT NULL DEFAULT true,
  failed_count     int NOT NULL DEFAULT 0 CHECK (failed_count >= 0),
  locked_until     timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CHECK ((phone_hmac IS NULL) = (phone_enc IS NULL) AND (phone_hmac IS NULL) = (phone_last4 IS NULL))
);
CREATE INDEX coaches_scope_idx ON coaches (branch, team);
CREATE INDEX coaches_staff_no_idx ON coaches (staff_no);

CREATE TABLE admin_users (
  id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  username              text NOT NULL UNIQUE,
  display_name          text NOT NULL,
  password_hash         text NOT NULL,
  must_change_password  boolean NOT NULL DEFAULT true,
  role                  text NOT NULL CHECK (role IN ('admin','branch_head','team_lead')),
  scope_branch          text,
  scope_team            text,
  active                boolean NOT NULL DEFAULT true,
  failed_count          int NOT NULL DEFAULT 0 CHECK (failed_count >= 0),
  locked_until          timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT admin_scope_ck CHECK (
       (role = 'admin'       AND scope_branch IS NULL     AND scope_team IS NULL)
    OR (role = 'branch_head' AND scope_branch IS NOT NULL AND scope_team IS NULL)
    OR (role = 'team_lead'   AND scope_branch IS NOT NULL AND scope_team IS NOT NULL))
);

CREATE TABLE sessions (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  token_hash     bytea NOT NULL UNIQUE,               -- 只存 SHA-256(令牌)，不存明文
  coach_id       bigint REFERENCES coaches(id),
  admin_id       bigint REFERENCES admin_users(id),
  device_id      text,
  play_nonce     text,                                -- 当前播放会话；打开新资料即替换（R-23）
  ip             inet,
  user_agent     text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  last_seen_at   timestamptz NOT NULL DEFAULT now(),
  expires_at     timestamptz NOT NULL,
  revoked_at     timestamptz,
  revoke_reason  text CHECK (revoke_reason IN ('logout','replaced','pin_reset','disabled','password_reset')),
  CHECK (num_nonnulls(coach_id, admin_id) = 1)
);
-- R-06 单设备登录：同一教练最多一条未撤销会话
CREATE UNIQUE INDEX sessions_one_per_coach ON sessions (coach_id) WHERE revoked_at IS NULL AND coach_id IS NOT NULL;
CREATE INDEX sessions_admin_idx ON sessions (admin_id) WHERE revoked_at IS NULL;

CREATE TABLE login_attempts (                         -- 2 个 worker 共用的限速依据（R-05）
  id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind             text NOT NULL CHECK (kind IN ('coach','admin')),
  identifier_hash  bytea NOT NULL,
  ip               inet NOT NULL,
  success          boolean NOT NULL,
  at               timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX login_attempts_ip_idx ON login_attempts (kind, ip, at DESC);

CREATE TABLE app_settings (                           -- 全局设置，只有一行
  id                boolean PRIMARY KEY DEFAULT true CHECK (id),
  default_pass_pct  int CHECK (default_pass_pct BETWEEN 1 AND 100),  -- 没有预设值，见 D-02
  updated_at        timestamptz NOT NULL DEFAULT now(),
  updated_by        bigint REFERENCES admin_users(id)
);
INSERT INTO app_settings DEFAULT VALUES;

-- ========== 2. 课程、类别、资料 ==========

CREATE TABLE courses (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name           text NOT NULL UNIQUE,
  sort           int NOT NULL DEFAULT 0,
  pass_pct       int CHECK (pass_pct BETWEEN 1 AND 100),   -- NULL = 用全局及格线（R-40）
  draw_count     int CHECK (draw_count >= 1),              -- 上限由应用层校验（R-31）
  duration_min   int CHECK (duration_min BETWEEN 1 AND 300),
  relearn_mode   text NOT NULL DEFAULT 'linked' CHECK (relearn_mode IN ('linked','full')),
  reveal_policy  text NOT NULL DEFAULT 'after_pass' CHECK (reveal_policy IN ('after_pass','on_fail')),  -- D-04
  published      boolean NOT NULL DEFAULT false,
  published_at   timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT course_publish_ck CHECK (NOT published OR (draw_count IS NOT NULL AND duration_min IS NOT NULL))
);

-- 必修范围：一行内各非空条件同时满足，多行之间满足任一即必修；三列全空 = 全员（R-12）
CREATE TABLE course_targets (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  course_id  bigint NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
  branch     text,
  team       text,
  board      text CHECK (board IN ('snowboard','ski')),
  CHECK (team IS NULL OR branch IS NOT NULL),
  UNIQUE NULLS NOT DISTINCT (course_id, branch, team, board)
);

CREATE TABLE course_categories (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  course_id   bigint NOT NULL REFERENCES courses(id),
  name        text NOT NULL CHECK (btrim(name) <> ''),
  sort        int NOT NULL DEFAULT 0,
  active      boolean NOT NULL DEFAULT true,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (course_id, name),
  UNIQUE (id, course_id)                              -- 供复合外键引用，保证类别属于同一课程
);

CREATE TABLE materials (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  course_id      bigint NOT NULL REFERENCES courses(id),
  category_id    bigint NOT NULL,
  type           text NOT NULL CHECK (type IN ('video','doc')),
  title          text NOT NULL CHECK (btrim(title) <> ''),
  sort           int NOT NULL DEFAULT 0,
  status         text NOT NULL CHECK (status IN ('queued','transcoding','failed','ready','published','archived')),
  required_pct   int NOT NULL DEFAULT 95 CHECK (required_pct BETWEEN 1 AND 100),
  min_stay_sec   int NOT NULL DEFAULT 30 CHECK (min_stay_sec >= 0),
  duration_sec   numeric(8,3),
  body_html      text,                                -- 图文正文，入库前做白名单清洗
  source_path    text,                                -- 原片路径；发布后删除并置 NULL（R-16）
  hls_dir        text UNIQUE,                         -- 相对 HLS 根目录，含随机段
  hls_key_enc    bytea,
  published_at   timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (category_id, course_id) REFERENCES course_categories (id, course_id),
  CONSTRAINT video_duration_ck CHECK (type <> 'video' OR (duration_sec > 0 AND duration_sec <= 1800 AND duration_sec IS NOT NULL)),
  CONSTRAINT doc_ck CHECK (type <> 'doc' OR (body_html IS NOT NULL AND status IN ('ready','published','archived'))),
  CONSTRAINT video_ready_ck CHECK (type <> 'video' OR status NOT IN ('ready','published') OR (hls_dir IS NOT NULL AND hls_key_enc IS NOT NULL))
);
CREATE INDEX materials_course_idx ON materials (course_id, status, sort);
CREATE INDEX materials_category_idx ON materials (category_id) WHERE status = 'published';

CREATE TABLE uploads (                                -- 分片上传任务，断点续传依据
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  course_id    bigint NOT NULL REFERENCES courses(id),
  category_id  bigint NOT NULL,
  title        text NOT NULL,
  filename     text NOT NULL,
  size_bytes   bigint NOT NULL CHECK (size_bytes > 0),
  chunk_size   int NOT NULL DEFAULT 10485760 CHECK (chunk_size > 0),
  status       text NOT NULL DEFAULT 'uploading' CHECK (status IN ('uploading','completed','rejected','expired')),
  reject_code  text,
  material_id  bigint REFERENCES materials(id),
  created_by   bigint NOT NULL REFERENCES admin_users(id),
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (category_id, course_id) REFERENCES course_categories (id, course_id)
);

CREATE TABLE transcode_jobs (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  material_id   bigint NOT NULL REFERENCES materials(id),
  status        text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed')),
  attempt       int NOT NULL DEFAULT 0 CHECK (attempt BETWEEN 0 AND 3),   -- 首次 + 自动重试 2 次
  error         text,
  queued_at     timestamptz NOT NULL DEFAULT now(),
  started_at    timestamptz,
  heartbeat_at  timestamptz,
  finished_at   timestamptz
);
CREATE UNIQUE INDEX transcode_one_active_per_material ON transcode_jobs (material_id) WHERE status IN ('queued','running');
CREATE UNIQUE INDEX transcode_one_running ON transcode_jobs ((true)) WHERE status = 'running';  -- 全局同时只转 1 个（R-15）

-- ========== 3. 学习进度 ==========

CREATE TABLE coach_courses (                          -- 每人每课一行，状态机见 states.md
  coach_id    bigint NOT NULL REFERENCES coaches(id),
  course_id   bigint NOT NULL REFERENCES courses(id),
  round       int NOT NULL DEFAULT 1 CHECK (round >= 1),
  stage       text NOT NULL DEFAULT 'learning' CHECK (stage IN ('learning','exam_ready','in_exam','relearning')),
  passed_at   timestamptz,                            -- 一旦写入不再清空（R-43），作废唯一及格场次除外（R-38）
  best_pct    numeric(5,2) CHECK (best_pct BETWEEN 0 AND 100),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (coach_id, course_id),
  CHECK (passed_at IS NULL OR stage <> 'relearning')  -- 过关后重考不及格也不重学（R-43）
);

CREATE TABLE progress (
  coach_id       bigint NOT NULL REFERENCES coaches(id),
  material_id    bigint NOT NULL REFERENCES materials(id),
  round          int NOT NULL CHECK (round >= 1),
  max_pos_sec    numeric(8,3) NOT NULL DEFAULT 0 CHECK (max_pos_sec >= 0),  -- 连续看到的最远位置
  last_pos_sec   numeric(8,3) NOT NULL DEFAULT 0 CHECK (last_pos_sec >= 0), -- 续播位置
  last_beat_at   timestamptz,                         -- NULL = 当前未在播放
  opened_at      timestamptz NOT NULL DEFAULT now(),
  completed_at   timestamptz,
  PRIMARY KEY (coach_id, material_id, round)
);

-- ========== 4. 题库与考试 ==========

CREATE TABLE questions (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  course_id    bigint NOT NULL REFERENCES courses(id),
  category_id  bigint NOT NULL,
  version      int NOT NULL DEFAULT 1 CHECK (version >= 1),
  type         text NOT NULL CHECK (type IN ('single','multiple','judge')),
  stem         text NOT NULL CHECK (btrim(stem) <> ''),
  options      jsonb NOT NULL,                        -- [{"key":"A","text":"…"}]，判断题固定 A=对、B=错
  answer       text[] NOT NULL,                       -- 升序，如 {A,C,D}
  analysis     text,
  status       text NOT NULL DEFAULT 'pending_review' CHECK (status IN ('pending_review','active','inactive')),
  source_ref   text,                                  -- 如「双板-多选-12」
  note         text,
  reviewed_by  bigint REFERENCES admin_users(id),
  reviewed_at  timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (category_id, course_id) REFERENCES course_categories (id, course_id),
  CONSTRAINT options_ck CHECK (jsonb_typeof(options) = 'array' AND jsonb_array_length(options) BETWEEN 2 AND 6),
  CONSTRAINT answer_keys_ck CHECK (answer <@ ARRAY['A','B','C','D','E','F'] AND array_position(answer, NULL) IS NULL),
  CONSTRAINT answer_count_ck CHECK (
       (type = 'single'   AND cardinality(answer) = 1)
    OR (type = 'multiple' AND cardinality(answer) >= 2)
    OR (type = 'judge'    AND cardinality(answer) = 1 AND answer <@ ARRAY['A','B'] AND jsonb_array_length(options) = 2)),
  CONSTRAINT active_reviewed_ck CHECK (status <> 'active' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL))  -- R-28
);
CREATE INDEX questions_pool_idx ON questions (course_id, status);
CREATE UNIQUE INDEX questions_source_uq ON questions (course_id, source_ref) WHERE source_ref IS NOT NULL;

CREATE TABLE exams (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  coach_id       bigint NOT NULL REFERENCES coaches(id),
  course_id      bigint NOT NULL REFERENCES courses(id),
  round          int NOT NULL CHECK (round >= 1),
  attempt_no     int NOT NULL CHECK (attempt_no >= 1),
  pass_pct       int NOT NULL CHECK (pass_pct BETWEEN 1 AND 100),        -- 开考时快照
  reveal_policy  text NOT NULL CHECK (reveal_policy IN ('after_pass','on_fail')),
  total_count    int NOT NULL CHECK (total_count >= 1),
  started_at     timestamptz NOT NULL DEFAULT now(),
  deadline_at    timestamptz NOT NULL,
  submitted_at   timestamptz,
  submit_reason  text CHECK (submit_reason IN ('manual','timeout','switch')),
  correct_count  int,
  score_pct      numeric(5,2),
  passed         boolean,
  leave_count    int NOT NULL DEFAULT 0 CHECK (leave_count >= 0),
  voided_at      timestamptz,                         -- 管理员作废误判场次（R-38）
  voided_by      bigint REFERENCES admin_users(id),
  void_reason    text,
  UNIQUE (coach_id, course_id, attempt_no),
  CHECK (deadline_at > started_at),
  CONSTRAINT exam_submit_ck CHECK (num_nonnulls(submitted_at, submit_reason, correct_count, score_pct, passed) IN (0,5)),
  CONSTRAINT exam_count_ck CHECK (correct_count IS NULL OR correct_count BETWEEN 0 AND total_count),
  CONSTRAINT exam_void_ck CHECK (num_nonnulls(voided_at, voided_by, void_reason) IN (0,3) AND (voided_at IS NULL OR submitted_at IS NOT NULL))
);
CREATE UNIQUE INDEX exams_one_open_per_coach ON exams (coach_id) WHERE submitted_at IS NULL;   -- R-30
CREATE INDEX exams_course_idx ON exams (course_id, submitted_at DESC);
CREATE INDEX exams_open_deadline_idx ON exams (deadline_at) WHERE submitted_at IS NULL;

CREATE TABLE exam_items (
  exam_id           bigint NOT NULL REFERENCES exams(id),
  seq               int NOT NULL CHECK (seq >= 1),
  question_id       bigint NOT NULL REFERENCES questions(id),
  question_version  int NOT NULL,
  category_id       bigint NOT NULL REFERENCES course_categories(id),
  snapshot          jsonb NOT NULL,                   -- {type, stem, options(乱序后), answer, analysis}
  chosen            text[],                           -- 升序；NULL = 未作答
  correct           boolean,                          -- 交卷时写入
  answered_at       timestamptz,
  PRIMARY KEY (exam_id, seq),
  UNIQUE (exam_id, question_id)
);

CREATE TABLE exam_events (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  exam_id      bigint NOT NULL REFERENCES exams(id),
  type         text NOT NULL CHECK (type IN ('leave','return','reconnect')),
  at           timestamptz NOT NULL DEFAULT now(),    -- 一律用服务端时间
  duration_ms  bigint CHECK (duration_ms >= 0),       -- return 时由服务端计算
  counted      boolean NOT NULL DEFAULT false
);
CREATE INDEX exam_events_exam_idx ON exam_events (exam_id, at);

CREATE TABLE relearn_tasks (                          -- 不及格当场固化重学清单，之后改类别不影响（R-42）
  exam_id       bigint NOT NULL REFERENCES exams(id),
  material_id   bigint NOT NULL REFERENCES materials(id),
  coach_id      bigint NOT NULL REFERENCES coaches(id),
  course_id     bigint NOT NULL REFERENCES courses(id),
  round         int NOT NULL CHECK (round >= 2),
  cancelled_at  timestamptz,
  PRIMARY KEY (exam_id, material_id)
);
CREATE INDEX relearn_tasks_coach_idx ON relearn_tasks (coach_id, course_id, round) WHERE cancelled_at IS NULL;

-- ========== 5. 导入与审计 ==========

CREATE TABLE import_batches (                         -- 先预检、后提交
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind          text NOT NULL CHECK (kind IN ('roster','questions')),
  filename      text NOT NULL,
  payload_enc   bytea,                                -- 解析后的行；含手机号，必须加密；提交或过期后置 NULL
  report        jsonb NOT NULL,                       -- 预检结果，不得含完整手机号
  status        text NOT NULL DEFAULT 'previewed' CHECK (status IN ('previewed','committed','expired')),
  created_by    bigint NOT NULL REFERENCES admin_users(id),
  created_at    timestamptz NOT NULL DEFAULT now(),
  committed_at  timestamptz,
  CHECK (status = 'previewed' OR payload_enc IS NULL)
);

CREATE TABLE audit_logs (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  actor_type   text NOT NULL CHECK (actor_type IN ('admin','coach','system')),
  actor_id     bigint,
  action       text NOT NULL,                         -- 取值见 api.md 第 7 节
  target_type  text,
  target_id    text,
  detail       jsonb NOT NULL DEFAULT '{}'::jsonb,    -- 不得含完整手机号、PIN、密码、令牌
  ip           inet,
  at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_logs_at_idx ON audit_logs (at DESC);
CREATE INDEX audit_logs_action_idx ON audit_logs (action, at DESC);

CREATE FUNCTION audit_logs_readonly() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_logs is append-only';
END $$;
CREATE TRIGGER audit_logs_no_change BEFORE UPDATE OR DELETE ON audit_logs
  FOR EACH ROW EXECUTE FUNCTION audit_logs_readonly();

COMMIT;
