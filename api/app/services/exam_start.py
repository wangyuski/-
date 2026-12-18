"""Exam start (question drawing & snapshotting), active exam fetch, and answer saving.

Implements:
- R-12: Only published courses required for the coach can be started.
- R-24: Pre-exam material completion recheck (reverting round-1 exam_ready -> learning on new materials).
- R-25: Judge questions keep fixed option order (A=对, B=错); single/multiple options are shuffled.
- R-30: One open exam per coach; repeated start on same course returns existing exam without redrawing.
- R-31 / R-40 / R-45: Enforce course publish rules, effective pass_pct, and active question pool >= draw_count.
- R-32: Cryptographically random drawing (secrets.SystemRandom) and immutable JSONB snapshots.
- R-33: Strict whitelist Pydantic response models; zero answer/analysis/correct leakage while active.
- R-34 / R-35: Immediate per-item save with atomic server-clock deadline guard.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import AppError, ErrorCode
from app.models import (
    AppSetting,
    Coach,
    Course,
    Exam,
    ExamItem,
    Question,
)
from app.services.coach_course import (
    STAGE_EXAM_READY,
    STAGE_LEARNING,
    get_or_create_coach_course,
    maybe_unlock_exam,
    recheck_ready_before_exam,
    transition_to_in_exam,
)
from app.services.course_rules import (
    coach_matches_course_targets,
    effective_pass_pct,
    publish_blockers,
)

_SYS_RANDOM = secrets.SystemRandom()


# ========== Strict R-33 Whitelist Response Models ==========


class ExamOptionResponse(BaseModel):
    """Single option exposed during an active exam (key is original option key)."""

    model_config = ConfigDict(extra="forbid")

    key: str
    text: str


class ExamItemActiveResponse(BaseModel):
    """Single question item exposed during an active exam (NO answer/analysis/correct)."""

    model_config = ConfigDict(extra="forbid")

    seq: int
    type: str
    stem: str
    options: list[ExamOptionResponse]
    chosen: list[str]


class ExamActiveResponse(BaseModel):
    """Strict whitelist payload for POST /api/courses/{id}/exams and GET /api/exams/{id}."""

    model_config = ConfigDict(extra="forbid")

    id: int
    course_id: int
    course_name: str
    attempt_no: int
    server_now: str
    deadline_at: str
    leave_count: int
    items: list[ExamItemActiveResponse]


class SaveExamItemResponse(BaseModel):
    """Response payload for PUT /api/exams/{id}/items/{seq}."""

    model_config = ConfigDict(extra="forbid")

    saved: bool
    answered_count: int


# ========== Helpers ==========


def _format_dt(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_effective_now(db: Session, *, now: datetime, use_db_clock: bool) -> datetime:
    if use_db_clock:
        db_now = db.scalar(select(func.now()))
        if isinstance(db_now, datetime):
            return db_now
    return now


def _is_unique_violation(exc: IntegrityError, constraint_needle: str = "") -> bool:
    orig = exc.orig
    if orig is None:
        return False
    pgcode = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if pgcode != "23505":
        return False
    if not constraint_needle:
        return True
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) or ""
    if constraint_needle in constraint_name:
        return True
    return constraint_needle in str(orig)


def _build_question_snapshot(question: Question) -> dict[str, Any]:
    """Build immutable exam_items.snapshot JSONB dict (R-25, R-32, T-15 #3).

    Keys are fixed to: type, stem, options, answer, analysis.
    - Judge questions keep fixed option order (R-25).
    - Single/multiple options are shuffled with secrets.SystemRandom while keeping original keys.
    """
    options_copy: list[dict[str, str]] = [
        {"key": str(opt["key"]), "text": str(opt["text"])}
        for opt in question.options
    ]
    if question.type != "judge":
        _SYS_RANDOM.shuffle(options_copy)

    answer_keys = sorted(str(k) for k in question.answer)
    return {
        "type": str(question.type),
        "stem": str(question.stem),
        "options": options_copy,
        "answer": answer_keys,
        "analysis": question.analysis,
    }


def build_active_exam_response(
    *,
    exam: Exam,
    course_name: str,
    items: list[ExamItem],
    server_now: datetime,
) -> ExamActiveResponse:
    """Serialize an active exam through strict whitelist fields only (R-33)."""
    active_items: list[ExamItemActiveResponse] = []
    for item in items:
        snap = item.snapshot
        raw_options = snap.get("options", [])
        options = [
            ExamOptionResponse(key=str(opt["key"]), text=str(opt["text"]))
            for opt in raw_options
        ]
        chosen = list(item.chosen) if item.chosen else []
        active_items.append(
            ExamItemActiveResponse(
                seq=int(item.seq),
                type=str(snap["type"]),
                stem=str(snap["stem"]),
                options=options,
                chosen=chosen,
            )
        )

    return ExamActiveResponse(
        id=int(exam.id),
        course_id=int(exam.course_id),
        course_name=course_name,
        attempt_no=int(exam.attempt_no),
        server_now=_format_dt(server_now),
        deadline_at=_format_dt(exam.deadline_at),
        leave_count=int(exam.leave_count),
        items=active_items,
    )


def _load_exam_items(db: Session, exam_id: int) -> list[ExamItem]:
    return list(
        db.scalars(
            select(ExamItem)
            .where(ExamItem.exam_id == exam_id)
            .order_by(ExamItem.seq.asc())
        ).all()
    )


def _is_course_required_and_published(db: Session, *, coach: Coach, course_id: int) -> bool:
    matched = db.scalar(
        select(Course.id).where(
            Course.id == course_id,
            Course.published.is_(True),
            coach_matches_course_targets(
                Course.id,
                branch_expr=coach.branch,
                team_expr=coach.team,
                board_expr=coach.board,
            ),
        )
    )
    return matched is not None


def _handle_existing_open_exam(
    db: Session,
    *,
    open_exam: Exam,
    requested_course_id: int,
    course_name: str,
    effective_now: datetime,
) -> tuple[ExamActiveResponse, bool]:
    if open_exam.course_id != requested_course_id:
        raise AppError(
            ErrorCode.INVALID_STATE,
            "你有另一门课程的考试正在进行中",
            details={"open_exam_id": int(open_exam.id)},
        )

    if effective_now >= open_exam.deadline_at:
        raise AppError(
            ErrorCode.EXAM_CLOSED,
            "考试已到时，请查看结果",
            details={"exam_id": int(open_exam.id)},
        )

    items = _load_exam_items(db, open_exam.id)
    return (
        build_active_exam_response(
            exam=open_exam,
            course_name=course_name,
            items=items,
            server_now=effective_now,
        ),
        False,
    )


# ========== Service Entrypoints ==========


def start_exam(
    db: Session,
    *,
    coach: Coach,
    course_id: int,
    now: datetime,
    use_db_clock: bool = True,
) -> tuple[ExamActiveResponse, bool]:
    """Start a new exam or return an existing in-progress exam for the same course.

    Returns (ExamActiveResponse, created: bool) where created=True -> HTTP 201, False -> HTTP 200.
    """
    course = db.scalar(select(Course).where(Course.id == course_id))
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    is_accessible = _is_course_required_and_published(db, coach=coach, course_id=course_id)
    if not is_accessible:
        # Unpublishing a course does not affect an already in-progress exam (api.md §5).
        existing_same_course = db.scalar(
            select(Exam).where(
                Exam.coach_id == coach.id,
                Exam.course_id == course_id,
                Exam.submitted_at.is_(None),
            )
        )
        if existing_same_course is None:
            raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    effective_now = _resolve_effective_now(db, now=now, use_db_clock=use_db_clock)

    # Canonical lock order (states.md §2): lock coach_courses first, then exams.
    coach_course = get_or_create_coach_course(
        db,
        coach_id=coach.id,
        course_id=course_id,
        now=effective_now,
        lock=True,
    )

    # Check if this coach already has ANY open exam (R-30).
    open_exam = db.scalar(
        select(Exam)
        .where(
            Exam.coach_id == coach.id,
            Exam.submitted_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if open_exam is not None:
        return _handle_existing_open_exam(
            db,
            open_exam=open_exam,
            requested_course_id=course_id,
            course_name=course.name,
            effective_now=effective_now,
        )

    # No open exam exists; course must be published & required for this coach (R-12).
    if not is_accessible:
        db.rollback()
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    # Re-check R-24 material completion; commit stage revert (exam_ready -> learning) if triggered.
    prev_stage = coach_course.stage
    missing_ids = recheck_ready_before_exam(db, coach_course, now=effective_now)
    if missing_ids:
        if coach_course.stage != prev_stage:
            db.commit()
        else:
            db.rollback()
        raise AppError(
            ErrorCode.MATERIALS_INCOMPLETE,
            f"还有 {len(missing_ids)} 份资料未看完",
            details={"material_ids": missing_ids},
        )

    if coach_course.stage == STAGE_LEARNING:
        maybe_unlock_exam(db, coach_course, now=effective_now)

    if coach_course.stage != STAGE_EXAM_READY:
        db.rollback()
        raise AppError(ErrorCode.INVALID_STATE, "当前学习状态不可开考")

    # Validate course publish rules (R-31, R-40, R-45).
    blockers = publish_blockers(db, course_id)
    if blockers:
        db.rollback()
        raise AppError(
            ErrorCode.COURSE_RULE_VIOLATED,
            "课程暂不满足开考条件",
            details={"reasons": blockers},
        )

    setting = db.scalar(select(AppSetting).where(AppSetting.id.is_(True)))
    default_pct = setting.default_pass_pct if setting is not None else None
    pass_pct = effective_pass_pct(course, default_pct)
    if pass_pct is None or course.draw_count is None or course.duration_min is None:
        db.rollback()
        raise AppError(ErrorCode.COURSE_RULE_VIOLATED, "课程考试参数未完整配置")

    active_questions = list(
        db.scalars(
            select(Question)
            .where(
                Question.course_id == course_id,
                Question.status == "active",
            )
            .order_by(Question.id.asc())
        ).all()
    )
    if len(active_questions) < course.draw_count:
        db.rollback()
        raise AppError(
            ErrorCode.COURSE_RULE_VIOLATED,
            "课程启用题数不足，无法开考",
            details={"reasons": ["NOT_ENOUGH_QUESTIONS"]},
        )

    drawn_questions = _SYS_RANDOM.sample(active_questions, course.draw_count)

    max_attempt = db.scalar(
        select(func.coalesce(func.max(Exam.attempt_no), 0)).where(
            Exam.coach_id == coach.id,
            Exam.course_id == course_id,
        )
    )
    attempt_no = int(max_attempt or 0) + 1
    started_at = effective_now
    deadline_at = started_at + timedelta(minutes=int(course.duration_min))

    exam = Exam(
        coach_id=coach.id,
        course_id=course.id,
        round=int(coach_course.round),
        attempt_no=attempt_no,
        pass_pct=int(pass_pct),
        reveal_policy=str(course.reveal_policy),
        total_count=int(course.draw_count),
        started_at=started_at,
        deadline_at=deadline_at,
        leave_count=0,
    )

    try:
        db.add(exam)
        db.flush()

        exam_items: list[ExamItem] = []
        for seq, question in enumerate(drawn_questions, start=1):
            snapshot = _build_question_snapshot(question)
            exam_items.append(
                ExamItem(
                    exam_id=exam.id,
                    seq=seq,
                    question_id=question.id,
                    question_version=int(question.version),
                    category_id=question.category_id,
                    snapshot=snapshot,
                    chosen=None,
                    correct=None,
                    answered_at=None,
                )
            )
        db.add_all(exam_items)

        transition_to_in_exam(db, coach_course, now=effective_now)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if _is_unique_violation(exc, "exams_one_open_per_coach"):
            existing_open = db.scalar(
                select(Exam).where(
                    Exam.coach_id == coach.id,
                    Exam.submitted_at.is_(None),
                )
            )
            if existing_open is not None:
                refreshed_now = _resolve_effective_now(db, now=now, use_db_clock=use_db_clock)
                return _handle_existing_open_exam(
                    db,
                    open_exam=existing_open,
                    requested_course_id=course_id,
                    course_name=course.name,
                    effective_now=refreshed_now,
                )
        raise

    return (
        build_active_exam_response(
            exam=exam,
            course_name=course.name,
            items=exam_items,
            server_now=effective_now,
        ),
        True,
    )


def get_active_exam(
    db: Session,
    *,
    coach: Coach,
    exam_id: int,
    now: datetime,
    use_db_clock: bool = True,
) -> ExamActiveResponse:
    """Fetch an in-progress exam owned by the current coach (strict R-33 whitelist)."""
    row = db.execute(
        select(Exam, Course.name)
        .join(Course, Course.id == Exam.course_id)
        .where(
            Exam.id == exam_id,
            Exam.coach_id == coach.id,
        )
    ).first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")

    exam, course_name = row
    effective_now = _resolve_effective_now(db, now=now, use_db_clock=use_db_clock)

    if exam.submitted_at is not None or effective_now >= exam.deadline_at:
        raise AppError(ErrorCode.EXAM_CLOSED, "考试已交卷或已到时")

    items = _load_exam_items(db, exam.id)
    return build_active_exam_response(
        exam=exam,
        course_name=course_name,
        items=items,
        server_now=effective_now,
    )


def save_exam_item_answer(
    db: Session,
    *,
    coach: Coach,
    exam_id: int,
    seq: int,
    chosen: list[str],
    now: datetime,
    use_db_clock: bool = True,
) -> SaveExamItemResponse:
    """Validate and save one item's chosen keys using an atomic deadline-guarded UPDATE."""
    if seq < 1:
        raise AppError(ErrorCode.NOT_FOUND, "题目不存在")

    row = db.execute(
        select(Exam, ExamItem)
        .join(ExamItem, ExamItem.exam_id == Exam.id)
        .where(
            Exam.id == exam_id,
            Exam.coach_id == coach.id,
            ExamItem.seq == seq,
        )
    ).first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "题目不存在")

    _exam, item = row
    snapshot = item.snapshot
    valid_keys = {str(opt["key"]) for opt in snapshot.get("options", [])}

    invalid_keys = [key for key in chosen if key not in valid_keys]
    if invalid_keys:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "包含无效的选项",
            details={
                "fields": [
                    {
                        "field": "chosen",
                        "reason": f"无效选项: {', '.join(invalid_keys)}",
                    }
                ]
            },
        )

    normalized = sorted(set(chosen))
    q_type = str(snapshot.get("type", ""))
    if q_type in ("single", "judge") and len(normalized) > 1:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "单选题和判断题最多只能选择一个选项",
            details={
                "fields": [
                    {
                        "field": "chosen",
                        "reason": "单选题和判断题最多只能选择一个选项",
                    }
                ]
            },
        )

    now_expr: Any = func.now() if use_db_clock else now
    db_chosen: list[str] | None = normalized if normalized else None
    db_answered_at: Any = now_expr if normalized else None

    # Single atomic UPDATE guarded by submitted_at IS NULL AND now() < deadline_at (T-15 #4, R-35).
    update_stmt = (
        update(ExamItem)
        .where(
            ExamItem.exam_id == exam_id,
            ExamItem.seq == seq,
            ExamItem.exam_id == Exam.id,
            Exam.coach_id == coach.id,
            Exam.submitted_at.is_(None),
            now_expr < Exam.deadline_at,
        )
        .values(
            chosen=db_chosen,
            answered_at=db_answered_at,
        )
    )
    result = db.execute(update_stmt)
    if (result.rowcount or 0) == 0:
        db.rollback()
        raise AppError(ErrorCode.EXAM_CLOSED, "考试已交卷或已到时")

    answered_count = int(
        db.scalar(
            select(func.count())
            .select_from(ExamItem)
            .where(
                ExamItem.exam_id == exam_id,
                ExamItem.chosen.is_not(None),
                func.cardinality(ExamItem.chosen) > 0,
            )
        )
        or 0
    )
    db.commit()
    return SaveExamItemResponse(saved=True, answered_count=answered_count)
