-- 约束断言。全部在事务内执行，最后回滚，不留数据。
-- 执行：psql -v ON_ERROR_STOP=1 -d wanlong_test -f schema_check.sql
-- 通过标志：最后一条 NOTICE 为 SCHEMA_CHECK_PASS，且退出码为 0。
BEGIN;

CREATE FUNCTION pg_temp.must_fail(label text, want text, q text) RETURNS void LANGUAGE plpgsql AS $$
DECLARE got text; nm text;
BEGIN
  BEGIN
    EXECUTE q;
  EXCEPTION WHEN OTHERS THEN
    GET STACKED DIAGNOSTICS got = RETURNED_SQLSTATE, nm = MESSAGE_TEXT;
    IF got <> want THEN RAISE EXCEPTION 'FAIL %: 期望 %，实际 % (%)', label, want, got, nm; END IF;
    RAISE NOTICE 'ok  %', label;
    RETURN;
  END;
  RAISE EXCEPTION 'FAIL %: 应被拒绝但成功了', label;
END $$;

DO $$
DECLARE n int;
BEGIN
  SELECT count(*) INTO n FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'
    AND table_name IN ('coaches','admin_users','sessions','login_attempts','app_settings','courses','course_targets',
    'course_categories','materials','uploads','transcode_jobs','coach_courses','progress','questions','exams',
    'exam_items','exam_events','relearn_tasks','import_batches','audit_logs');
  IF n <> 20 THEN RAISE EXCEPTION 'FAIL 表数量: %', n; END IF;
END $$;

-- 基础数据（显式高位 id，避免与现有数据冲突）
INSERT INTO admin_users (id,username,display_name,password_hash,role) OVERRIDING SYSTEM VALUE VALUES (900001,'chk_admin','检查','x','admin');
INSERT INTO coaches (id,name,branch) OVERRIDING SYSTEM VALUE VALUES (900001,'检查甲','一分校'),(900002,'检查乙','一分校');
INSERT INTO courses (id,name) OVERRIDING SYSTEM VALUE VALUES (900001,'检查课一'),(900002,'检查课二');
INSERT INTO course_categories (id,course_id,name) OVERRIDING SYSTEM VALUE VALUES (900001,900001,'教学理论'),(900002,900002,'教学理论');
INSERT INTO course_targets (course_id) VALUES (900001);
INSERT INTO materials (id,course_id,category_id,type,title,status,duration_sec) OVERRIDING SYSTEM VALUE
  VALUES (900001,900001,900001,'video','整 30 分钟','queued',1800);
INSERT INTO questions (id,course_id,category_id,type,stem,options,answer) OVERRIDING SYSTEM VALUE
  VALUES (900001,900001,900001,'multiple','题','[{"key":"A","text":"a"},{"key":"B","text":"b"}]','{A,B}');
INSERT INTO exams (id,coach_id,course_id,round,attempt_no,pass_pct,reveal_policy,total_count,deadline_at) OVERRIDING SYSTEM VALUE
  VALUES (900001,900001,900001,1,1,80,'after_pass',1,now()+interval '30 min');
INSERT INTO sessions (token_hash,coach_id,expires_at) VALUES ('\x01',900001,now()+interval '1 day');
INSERT INTO transcode_jobs (material_id,status) VALUES (900001,'queued');
INSERT INTO audit_logs (actor_type,action) VALUES ('system','chk');

SELECT pg_temp.must_fail('R-06 第二条有效会话','23505',$q$INSERT INTO sessions (token_hash,coach_id,expires_at) VALUES ('\x02',900001,now())$q$);
SELECT pg_temp.must_fail('会话必须且只能属于一方','23514',$q$INSERT INTO sessions (token_hash,coach_id,admin_id,expires_at) VALUES ('\x03',900002,900001,now())$q$);
SELECT pg_temp.must_fail('R-08 队长缺范围','23514',$q$INSERT INTO admin_users (username,display_name,password_hash,role,scope_branch) VALUES ('chk2','x','x','team_lead','一分校')$q$);
SELECT pg_temp.must_fail('手机号三列须同时有值','23514',$q$INSERT INTO coaches (name,branch,phone_last4) VALUES ('丙','一分校','1234')$q$);
SELECT pg_temp.must_fail('R-12 重复的全员范围','23505',$q$INSERT INTO course_targets (course_id) VALUES (900001)$q$);
SELECT pg_temp.must_fail('R-13 资料缺类别','23502',$q$INSERT INTO materials (course_id,type,title,status,duration_sec) VALUES (900001,'video','x','queued',60)$q$);
SELECT pg_temp.must_fail('R-13 类别属于其他课程','23503',$q$INSERT INTO materials (course_id,category_id,type,title,status,duration_sec) VALUES (900001,900002,'video','x','queued',60)$q$);
SELECT pg_temp.must_fail('R-13 删除被引用类别','23503',$q$DELETE FROM course_categories WHERE id=900001$q$);
SELECT pg_temp.must_fail('R-14 超过 1800 秒','23514',$q$INSERT INTO materials (course_id,category_id,type,title,status,duration_sec) VALUES (900001,900001,'video','x','queued',1800.001)$q$);
SELECT pg_temp.must_fail('R-14 视频缺时长','23514',$q$INSERT INTO materials (course_id,category_id,type,title,status) VALUES (900001,900001,'video','x','queued')$q$);
SELECT pg_temp.must_fail('未转码的视频不能发布','23514',$q$UPDATE materials SET status='published' WHERE id=900001$q$);
SELECT pg_temp.must_fail('同一资料重复排队','23505',$q$INSERT INTO transcode_jobs (material_id) VALUES (900001)$q$);
SELECT pg_temp.must_fail('R-25 多选只有一个答案','23514',$q$UPDATE questions SET answer='{A}' WHERE id=900001$q$);
SELECT pg_temp.must_fail('R-25 单选有两个答案','23514',$q$UPDATE questions SET type='single' WHERE id=900001$q$);
SELECT pg_temp.must_fail('R-28 未审核就启用','23514',$q$UPDATE questions SET status='active' WHERE id=900001$q$);
SELECT pg_temp.must_fail('R-30 同时两场考试','23505',$q$INSERT INTO exams (coach_id,course_id,round,attempt_no,pass_pct,reveal_policy,total_count,deadline_at) VALUES (900001,900002,1,1,80,'after_pass',1,now()+interval '1 min')$q$);
SELECT pg_temp.must_fail('交卷字段须同时写入','23514',$q$UPDATE exams SET submitted_at=now() WHERE id=900001$q$);
SELECT pg_temp.must_fail('R-38 作废须填原因','23514',$q$UPDATE exams SET submitted_at=now(),submit_reason='manual',correct_count=1,score_pct=100,passed=true,voided_at=now(),voided_by=900001 WHERE id=900001$q$);
SELECT pg_temp.must_fail('R-40 及格线超过 100','23514',$q$UPDATE courses SET pass_pct=101 WHERE id=900001$q$);
SELECT pg_temp.must_fail('R-43 已过关不得进入重学','23514',$q$INSERT INTO coach_courses (coach_id,course_id,stage,passed_at) VALUES (900002,900001,'relearning',now())$q$);
SELECT pg_temp.must_fail('R-45 缺抽题数与时长就发布','23514',$q$UPDATE courses SET published=true WHERE id=900001$q$);
SELECT pg_temp.must_fail('提交后须清除导入原始数据','23514',$q$INSERT INTO import_batches (kind,filename,payload_enc,report,status,created_by) VALUES ('roster','x','\x01','{}','committed',900001)$q$);
SELECT pg_temp.must_fail('审计日志不可修改','P0001',$q$UPDATE audit_logs SET action='x' WHERE action='chk'$q$);
SELECT pg_temp.must_fail('审计日志不可删除','P0001',$q$DELETE FROM audit_logs WHERE action='chk'$q$);

DO $$ BEGIN RAISE NOTICE 'SCHEMA_CHECK_PASS'; END $$;
ROLLBACK;
