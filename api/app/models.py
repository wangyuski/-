"""SQLAlchemy 2 ORM models mirroring db/migrations/001_init.sql (20 business tables)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

ALL_BUSINESS_TABLES: tuple[str, ...] = (
    "coaches",
    "admin_users",
    "sessions",
    "login_attempts",
    "app_settings",
    "courses",
    "course_targets",
    "course_categories",
    "materials",
    "uploads",
    "transcode_jobs",
    "coach_courses",
    "progress",
    "questions",
    "exams",
    "exam_items",
    "exam_events",
    "relearn_tasks",
    "import_batches",
    "audit_logs",
)


# ========== 1. 人员与登录 ==========


class Coach(Base):
    __tablename__ = "coaches"
    __table_args__ = (
        CheckConstraint("btrim(name) <> ''"),
        CheckConstraint("board IN ('snowboard','ski','both')"),
        CheckConstraint("status IN ('active','leave','disabled')"),
        CheckConstraint("failed_count >= 0"),
        CheckConstraint(
            "(phone_hmac IS NULL) = (phone_enc IS NULL) "
            "AND (phone_hmac IS NULL) = (phone_last4 IS NULL)"
        ),
        Index("coaches_scope_idx", "branch", "team"),
        Index("coaches_staff_no_idx", "staff_no"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    staff_no: Mapped[str | None] = mapped_column(Text, nullable=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    phone_hmac: Mapped[bytes | None] = mapped_column(LargeBinary, unique=True, nullable=True)
    phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    phone_last4: Mapped[str | None] = mapped_column(CHAR(4), nullable=True)
    branch: Mapped[str] = mapped_column(Text, nullable=False)
    team: Mapped[str | None] = mapped_column(Text, nullable=True)
    board_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    board: Mapped[str | None] = mapped_column(Text, nullable=True)
    grade: Mapped[str | None] = mapped_column(Text, nullable=True)
    duty: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="active", server_default=text("'active'")
    )
    pin_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    pin_must_change: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    failed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AdminUser(Base):
    __tablename__ = "admin_users"
    __table_args__ = (
        CheckConstraint("role IN ('admin','branch_head','team_lead')"),
        CheckConstraint("failed_count >= 0"),
        CheckConstraint(
            "(role = 'admin' AND scope_branch IS NULL AND scope_team IS NULL) "
            "OR (role = 'branch_head' AND scope_branch IS NOT NULL AND scope_team IS NULL) "
            "OR (role = 'team_lead' AND scope_branch IS NOT NULL AND scope_team IS NOT NULL)",
            name="admin_scope_ck",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    username: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    role: Mapped[str] = mapped_column(Text, nullable=False)
    scope_branch: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope_team: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    failed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AuthSession(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint(
            "revoke_reason IN ('logout','replaced','pin_reset','disabled','password_reset')"
        ),
        CheckConstraint("num_nonnulls(coach_id, admin_id) = 1"),
        Index(
            "sessions_one_per_coach",
            "coach_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL AND coach_id IS NOT NULL"),
        ),
        Index(
            "sessions_admin_idx",
            "admin_id",
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    coach_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("coaches.id"), nullable=True)
    admin_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("admin_users.id"), nullable=True
    )
    device_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    play_nonce: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip: Mapped[str | None] = mapped_column(INET, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class LoginAttempt(Base):
    __tablename__ = "login_attempts"
    __table_args__ = (
        CheckConstraint("kind IN ('coach','admin')"),
        Index("login_attempts_ip_idx", "kind", "ip", text("at DESC")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    identifier_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    ip: Mapped[str] = mapped_column(INET, nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AppSetting(Base):
    __tablename__ = "app_settings"
    __table_args__ = (
        CheckConstraint("id"),
        CheckConstraint("default_pass_pct BETWEEN 1 AND 100"),
    )

    id: Mapped[bool] = mapped_column(
        Boolean, primary_key=True, default=True, server_default=text("true")
    )
    default_pass_pct: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("admin_users.id"), nullable=True
    )


# ========== 2. 课程、类别、资料 ==========


class Course(Base):
    __tablename__ = "courses"
    __table_args__ = (
        CheckConstraint("pass_pct BETWEEN 1 AND 100"),
        CheckConstraint("draw_count >= 1"),
        CheckConstraint("duration_min BETWEEN 1 AND 300"),
        CheckConstraint("relearn_mode IN ('linked','full')"),
        CheckConstraint("reveal_policy IN ('after_pass','on_fail')"),
        CheckConstraint(
            "NOT published OR (draw_count IS NOT NULL AND duration_min IS NOT NULL)",
            name="course_publish_ck",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    pass_pct: Mapped[int | None] = mapped_column(Integer, nullable=True)
    draw_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relearn_mode: Mapped[str] = mapped_column(
        Text, nullable=False, default="linked", server_default=text("'linked'")
    )
    reveal_policy: Mapped[str] = mapped_column(
        Text, nullable=False, default="after_pass", server_default=text("'after_pass'")
    )
    published: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class CourseTarget(Base):
    __tablename__ = "course_targets"
    __table_args__ = (
        CheckConstraint("board IN ('snowboard','ski')"),
        CheckConstraint("team IS NULL OR branch IS NOT NULL"),
        UniqueConstraint(
            "course_id",
            "branch",
            "team",
            "board",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    course_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("courses.id", ondelete="CASCADE"), nullable=False
    )
    branch: Mapped[str | None] = mapped_column(Text, nullable=True)
    team: Mapped[str | None] = mapped_column(Text, nullable=True)
    board: Mapped[str | None] = mapped_column(Text, nullable=True)


class CourseCategory(Base):
    __tablename__ = "course_categories"
    __table_args__ = (
        CheckConstraint("btrim(name) <> ''"),
        UniqueConstraint("course_id", "name"),
        UniqueConstraint("id", "course_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    course_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("courses.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Material(Base):
    __tablename__ = "materials"
    __table_args__ = (
        ForeignKeyConstraint(
            ["category_id", "course_id"],
            ["course_categories.id", "course_categories.course_id"],
        ),
        CheckConstraint("type IN ('video','doc')"),
        CheckConstraint("btrim(title) <> ''"),
        CheckConstraint(
            "status IN ('queued','transcoding','failed','ready','published','archived')"
        ),
        CheckConstraint("required_pct BETWEEN 1 AND 100"),
        CheckConstraint("min_stay_sec >= 0"),
        CheckConstraint(
            "type <> 'video' OR (duration_sec > 0 AND duration_sec <= 1800 AND duration_sec IS NOT NULL)",
            name="video_duration_ck",
        ),
        CheckConstraint(
            "type <> 'doc' OR (body_html IS NOT NULL AND status IN ('ready','published','archived'))",
            name="doc_ck",
        ),
        CheckConstraint(
            "type <> 'video' OR status NOT IN ('ready','published') "
            "OR (hls_dir IS NOT NULL AND hls_key_enc IS NOT NULL)",
            name="video_ready_ck",
        ),
        Index("materials_course_idx", "course_id", "status", "sort"),
        Index(
            "materials_category_idx",
            "category_id",
            postgresql_where=text("status = 'published'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    course_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("courses.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    status: Mapped[str] = mapped_column(Text, nullable=False)
    required_pct: Mapped[int] = mapped_column(
        Integer, nullable=False, default=95, server_default=text("95")
    )
    min_stay_sec: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    duration_sec: Mapped[Decimal | None] = mapped_column(Numeric(8, 3), nullable=True)
    body_html: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    hls_dir: Mapped[str | None] = mapped_column(Text, unique=True, nullable=True)
    hls_key_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Upload(Base):
    __tablename__ = "uploads"
    __table_args__ = (
        ForeignKeyConstraint(
            ["category_id", "course_id"],
            ["course_categories.id", "course_categories.course_id"],
        ),
        CheckConstraint("size_bytes > 0"),
        CheckConstraint("chunk_size > 0"),
        CheckConstraint("status IN ('uploading','completed','rejected','expired')"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    course_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("courses.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chunk_size: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10485760, server_default=text("10485760")
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="uploading", server_default=text("'uploading'")
    )
    reject_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    material_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("materials.id"), nullable=True
    )
    created_by: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("admin_users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class TranscodeJob(Base):
    __tablename__ = "transcode_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','done','failed')"),
        CheckConstraint("attempt BETWEEN 0 AND 3"),
        Index(
            "transcode_one_active_per_material",
            "material_id",
            unique=True,
            postgresql_where=text("status IN ('queued','running')"),
        ),
        Index(
            "transcode_one_running",
            text("(true)"),
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    material_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("materials.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="queued", server_default=text("'queued'")
    )
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ========== 3. 学习进度 ==========


class CoachCourse(Base):
    __tablename__ = "coach_courses"
    __table_args__ = (
        CheckConstraint("round >= 1"),
        CheckConstraint("stage IN ('learning','exam_ready','in_exam','relearning')"),
        CheckConstraint("best_pct BETWEEN 0 AND 100"),
        CheckConstraint("passed_at IS NULL OR stage <> 'relearning'"),
    )

    coach_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("coaches.id"), primary_key=True)
    course_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("courses.id"), primary_key=True)
    round: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    stage: Mapped[str] = mapped_column(
        Text, nullable=False, default="learning", server_default=text("'learning'")
    )
    passed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    best_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Progress(Base):
    __tablename__ = "progress"
    __table_args__ = (
        CheckConstraint("round >= 1"),
        CheckConstraint("max_pos_sec >= 0"),
        CheckConstraint("last_pos_sec >= 0"),
    )

    coach_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("coaches.id"), primary_key=True)
    material_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("materials.id"), primary_key=True
    )
    round: Mapped[int] = mapped_column(Integer, primary_key=True)
    max_pos_sec: Mapped[Decimal] = mapped_column(
        Numeric(8, 3), nullable=False, default=Decimal("0"), server_default=text("0")
    )
    last_pos_sec: Mapped[Decimal] = mapped_column(
        Numeric(8, 3), nullable=False, default=Decimal("0"), server_default=text("0")
    )
    last_beat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ========== 4. 题库与考试 ==========


class Question(Base):
    __tablename__ = "questions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["category_id", "course_id"],
            ["course_categories.id", "course_categories.course_id"],
        ),
        CheckConstraint("version >= 1"),
        CheckConstraint("type IN ('single','multiple','judge')"),
        CheckConstraint("btrim(stem) <> ''"),
        CheckConstraint("status IN ('pending_review','active','inactive')"),
        CheckConstraint(
            "jsonb_typeof(options) = 'array' AND jsonb_array_length(options) BETWEEN 2 AND 6",
            name="options_ck",
        ),
        CheckConstraint(
            "answer <@ ARRAY['A','B','C','D','E','F'] AND array_position(answer, NULL) IS NULL",
            name="answer_keys_ck",
        ),
        CheckConstraint(
            "(type = 'single' AND cardinality(answer) = 1) "
            "OR (type = 'multiple' AND cardinality(answer) >= 2) "
            "OR (type = 'judge' AND cardinality(answer) = 1 AND answer <@ ARRAY['A','B'] "
            "AND jsonb_array_length(options) = 2)",
            name="answer_count_ck",
        ),
        CheckConstraint(
            "status <> 'active' OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="active_reviewed_ck",
        ),
        Index("questions_pool_idx", "course_id", "status"),
        Index(
            "questions_source_uq",
            "course_id",
            "source_ref",
            unique=True,
            postgresql_where=text("source_ref IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    course_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("courses.id"), nullable=False)
    category_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    type: Mapped[str] = mapped_column(Text, nullable=False)
    stem: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    answer: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    analysis: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending_review", server_default=text("'pending_review'")
    )
    source_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("admin_users.id"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Exam(Base):
    __tablename__ = "exams"
    __table_args__ = (
        UniqueConstraint("coach_id", "course_id", "attempt_no"),
        CheckConstraint("round >= 1"),
        CheckConstraint("attempt_no >= 1"),
        CheckConstraint("pass_pct BETWEEN 1 AND 100"),
        CheckConstraint("reveal_policy IN ('after_pass','on_fail')"),
        CheckConstraint("total_count >= 1"),
        CheckConstraint("submit_reason IN ('manual','timeout','switch')"),
        CheckConstraint("leave_count >= 0"),
        CheckConstraint("deadline_at > started_at"),
        CheckConstraint(
            "num_nonnulls(submitted_at, submit_reason, correct_count, score_pct, passed) IN (0,5)",
            name="exam_submit_ck",
        ),
        CheckConstraint(
            "correct_count IS NULL OR correct_count BETWEEN 0 AND total_count",
            name="exam_count_ck",
        ),
        CheckConstraint(
            "num_nonnulls(voided_at, voided_by, void_reason) IN (0,3) "
            "AND (voided_at IS NULL OR submitted_at IS NOT NULL)",
            name="exam_void_ck",
        ),
        Index(
            "exams_one_open_per_coach",
            "coach_id",
            unique=True,
            postgresql_where=text("submitted_at IS NULL"),
        ),
        Index("exams_course_idx", "course_id", text("submitted_at DESC")),
        Index(
            "exams_open_deadline_idx",
            "deadline_at",
            postgresql_where=text("submitted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    coach_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("coaches.id"), nullable=False)
    course_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("courses.id"), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    pass_pct: Mapped[int] = mapped_column(Integer, nullable=False)
    reveal_policy: Mapped[str] = mapped_column(Text, nullable=False)
    total_count: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submit_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    correct_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    leave_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("admin_users.id"), nullable=True
    )
    void_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class ExamItem(Base):
    __tablename__ = "exam_items"
    __table_args__ = (
        CheckConstraint("seq >= 1"),
        UniqueConstraint("exam_id", "question_id"),
    )

    exam_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("exams.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    question_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("questions.id"), nullable=False
    )
    question_version: Mapped[int] = mapped_column(Integer, nullable=False)
    category_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("course_categories.id"), nullable=False
    )
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    chosen: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExamEvent(Base):
    __tablename__ = "exam_events"
    __table_args__ = (
        CheckConstraint("type IN ('leave','return','reconnect')"),
        CheckConstraint("duration_ms >= 0"),
        Index("exam_events_exam_idx", "exam_id", "at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    exam_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("exams.id"), nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    counted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


class RelearnTask(Base):
    __tablename__ = "relearn_tasks"
    __table_args__ = (
        CheckConstraint("round >= 2"),
        Index(
            "relearn_tasks_coach_idx",
            "coach_id",
            "course_id",
            "round",
            postgresql_where=text("cancelled_at IS NULL"),
        ),
    )

    exam_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("exams.id"), primary_key=True)
    material_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("materials.id"), primary_key=True
    )
    coach_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("coaches.id"), nullable=False)
    course_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("courses.id"), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ========== 5. 导入与审计 ==========


class ImportBatch(Base):
    __tablename__ = "import_batches"
    __table_args__ = (
        CheckConstraint("kind IN ('roster','questions')"),
        CheckConstraint("status IN ('previewed','committed','expired')"),
        CheckConstraint("status = 'previewed' OR payload_enc IS NULL"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    payload_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    report: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="previewed", server_default=text("'previewed'")
    )
    created_by: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("admin_users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    committed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint("actor_type IN ('admin','coach','system')"),
        Index("audit_logs_at_idx", text("at DESC")),
        Index("audit_logs_action_idx", "action", text("at DESC")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    ip: Mapped[str | None] = mapped_column(INET, nullable=True)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


__all__ = [
    "ALL_BUSINESS_TABLES",
    "AdminUser",
    "AppSetting",
    "AuditLog",
    "AuthSession",
    "Coach",
    "CoachCourse",
    "Course",
    "CourseCategory",
    "CourseTarget",
    "Exam",
    "ExamEvent",
    "ExamItem",
    "ImportBatch",
    "LoginAttempt",
    "Material",
    "Progress",
    "Question",
    "RelearnTask",
    "TranscodeJob",
    "Upload",
]
