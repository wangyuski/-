"""Exam grading, finishing (manual/timeout/switch), screen-switch events, and result serialization.

Implements:
- R-24 / R-41 / R-42: Relearn task freezing in the same submit transaction (linked / full + fallback),
  plus resetting any prior-voided progress in the target round (states.md §2 step 5).
- R-35: Server-clock deadline enforcement; timeout sets submitted_at = deadline_at.
- R-36 / R-37: Screen-switch event tracking (leave -> return > 5000 ms counts 1; 3 counts auto-submits as switch).
- R-39: Exact-match grading for single/multiple/judge; 2 points per question.
- R-40: Exact integer pass check (correct * 100 >= pass_pct * total); score_pct for display only.
- R-43: Passed coaches keep passed_at and never enter relearning on retake failure; best_pct never drops.
- R-44 / D-04: Reveal policy snapshot ('after_pass' vs 'on_fail'); omit answer/analysis keys when unrevealed.
- states.md §1 & §2: Canonical lock order (coach_courses -> exams), idempotent finish_exam().
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.errors import AppError, ErrorCode
from app.models import (
    Coach,
    CoachCourse,
    Course,
    CourseCategory,
    Exam,
    ExamEvent,
    ExamItem,
    Material,
    Progress,
    RelearnTask,
)
from app.services.coach_course import (
    get_coach_course,
    reset_round_progress,
    transition_after_exam_submit,
)
from app.services.course_rules import coach_matches_course_targets
from app.services.exam_start import ExamOptionResponse

SubmitReason = Literal["manual", "timeout", "switch"]
ExamEventType = Literal["leave", "return", "reconnect"]

VALID_SUBMIT_REASONS: frozenset[str] = frozenset({"manual", "timeout", "switch"})
POINTS_PER_QUESTION = 2
SWITCH_THRESHOLD_MS = 5000
MAX_SWITCH_LEAVES = 3


# ========== Strict Response Models (api.md §4, R-44) ==========


class ExamResultItemHidden(BaseModel):
    """Per-item result when answers are NOT revealed (strictly omits answer & analysis keys)."""

    model_config = ConfigDict(extra="forbid")

    seq: int
    stem: str
    type: str
    options: list[ExamOptionResponse]
    chosen: list[str]
    correct: bool


class ExamResultItemRevealed(BaseModel):
    """Per-item result when answers ARE revealed (always includes answer & analysis)."""

    model_config = ConfigDict(extra="forbid")

    seq: int
    stem: str
    type: str
    options: list[ExamOptionResponse]
    chosen: list[str]
    correct: bool
    answer: list[str]
    analysis: str | None


class RelearnItemResponse(BaseModel):
    """Frozen relearn material entry attached to a failed exam result."""

    model_config = ConfigDict(extra="forbid")

    material_id: int
    title: str
    category: str
    completed: bool


class ExamResultResponse(BaseModel):
    """Response payload for POST /api/exams/{id}/submit and GET /api/exams/{id}/result (api.md §4)."""

    model_config = ConfigDict(extra="forbid")

    id: int
    course_id: int
    attempt_no: int
    submitted_at: str
    submit_reason: str
    correct_count: int
    total_count: int
    points: int
    full_points: int
    score_pct: float
    pass_pct: int
    passed: bool
    voided: bool
    leave_count: int
    answers_revealed: bool
    items: list[ExamResultItemRevealed | ExamResultItemHidden]
    relearn: list[RelearnItemResponse]


class ExamEventResponse(BaseModel):
    """Response payload for POST /api/exams/{id}/events (api.md §4)."""

    model_config = ConfigDict(extra="forbid")

    leave_count: int
    closed: bool


class CourseExamSummaryItem(BaseModel):
    """Summary entry for GET /api/courses/{id}/exams (api.md §4)."""

    model_config = ConfigDict(extra="forbid")

    id: int
    attempt_no: int
    submitted_at: str
    score_pct: float
    passed: bool
    submit_reason: str
    voided: bool


class CourseExamListResponse(BaseModel):
    """Response payload for GET /api/courses/{id}/exams (api.md §4)."""

    model_config = ConfigDict(extra="forbid")

    items: list[CourseExamSummaryItem]


# ========== Helpers ==========


def _format_dt(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def resolve_effective_now(db: Session, *, now: datetime, use_db_clock: bool) -> datetime:
    """Resolve current server time using PostgreSQL func.now() unless a test clock is injected."""
    if use_db_clock:
        db_now = db.scalar(select(func.now()))
        if isinstance(db_now, datetime):
            return db_now
    return now


def _should_reveal_answers(exam: Exam, *, force_reveal_answers: bool = False) -> bool:
    """Determine whether answer & analysis should be included (R-44, D-04)."""
    if force_reveal_answers:
        return True
    passed = bool(exam.passed)
    if exam.reveal_policy == "after_pass":
        return passed
    if exam.reveal_policy == "on_fail":
        return not passed
    return False


def _compute_duration_ms(start_at: datetime, end_at: datetime) -> int:
    """Exact non-negative millisecond difference between two datetimes using integer microseconds."""
    delta = end_at - start_at
    total_us = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if total_us <= 0:
        return 0
    return total_us // 1000


def _select_relearn_material_ids(
    db: Session,
    *,
    course_id: int,
    relearn_mode: str,
    wrong_items: list[ExamItem],
) -> list[int]:
    """Resolve currently published materials to freeze into relearn_tasks (R-41, R-42).

    - 'linked': union of wrong items' category_id -> published materials in those categories.
      Falls back to all published materials of the course if that set is empty.
    - 'full': all currently published materials of the course.
    """
    if relearn_mode == "linked":
        wrong_cat_ids = sorted({int(item.category_id) for item in wrong_items})
        if wrong_cat_ids:
            linked_ids = list(
                db.scalars(
                    select(Material.id)
                    .where(
                        Material.course_id == course_id,
                        Material.status == "published",
                        Material.category_id.in_(wrong_cat_ids),
                    )
                    .order_by(Material.sort.asc(), Material.id.asc())
                ).all()
            )
            if linked_ids:
                return [int(mid) for mid in linked_ids]

    full_ids = list(
        db.scalars(
            select(Material.id)
            .where(
                Material.course_id == course_id,
                Material.status == "published",
            )
            .order_by(Material.sort.asc(), Material.id.asc())
        ).all()
    )
    return [int(mid) for mid in full_ids]


def build_exam_result(
    db: Session,
    exam: Exam,
    *,
    force_reveal_answers: bool = False,
) -> ExamResultResponse:
    """Build strict ExamResultResponse for a submitted exam (reusable by coach & admin endpoints)."""
    if (
        exam.submitted_at is None
        or exam.submit_reason is None
        or exam.correct_count is None
        or exam.score_pct is None
        or exam.passed is None
    ):
        raise AppError(ErrorCode.INVALID_STATE, "考试尚未交卷")

    answers_revealed = _should_reveal_answers(exam, force_reveal_answers=force_reveal_answers)

    db_items = list(
        db.scalars(
            select(ExamItem)
            .where(ExamItem.exam_id == exam.id)
            .order_by(ExamItem.seq.asc())
        ).all()
    )

    result_items: list[ExamResultItemRevealed | ExamResultItemHidden] = []
    for item in db_items:
        snap = item.snapshot
        options = [
            ExamOptionResponse(key=str(opt["key"]), text=str(opt["text"]))
            for opt in snap.get("options", [])
        ]
        chosen = list(item.chosen) if item.chosen else []
        is_correct = bool(item.correct)

        if answers_revealed:
            answer = [str(k) for k in snap.get("answer", [])]
            raw_analysis = snap.get("analysis")
            analysis = str(raw_analysis) if raw_analysis is not None else None
            result_items.append(
                ExamResultItemRevealed(
                    seq=int(item.seq),
                    stem=str(snap["stem"]),
                    type=str(snap["type"]),
                    options=options,
                    chosen=chosen,
                    correct=is_correct,
                    answer=answer,
                    analysis=analysis,
                )
            )
        else:
            result_items.append(
                ExamResultItemHidden(
                    seq=int(item.seq),
                    stem=str(snap["stem"]),
                    type=str(snap["type"]),
                    options=options,
                    chosen=chosen,
                    correct=is_correct,
                )
            )

    relearn_rows = db.execute(
        select(
            Material.id,
            Material.title,
            Material.status,
            CourseCategory.name,
            Progress.completed_at,
        )
        .join(RelearnTask, RelearnTask.material_id == Material.id)
        .join(CourseCategory, CourseCategory.id == Material.category_id)
        .outerjoin(
            Progress,
            and_(
                Progress.coach_id == RelearnTask.coach_id,
                Progress.material_id == RelearnTask.material_id,
                Progress.round == RelearnTask.round,
            ),
        )
        .where(
            RelearnTask.exam_id == exam.id,
            RelearnTask.cancelled_at.is_(None),
        )
        .order_by(Material.sort.asc(), Material.id.asc())
    ).all()

    relearn_items = [
        RelearnItemResponse(
            material_id=int(mat_id),
            title=str(mat_title),
            category=str(cat_name),
            completed=(completed_at is not None) or (mat_status != "published"),
        )
        for mat_id, mat_title, mat_status, cat_name, completed_at in relearn_rows
    ]

    correct_count = int(exam.correct_count)
    total_count = int(exam.total_count)

    return ExamResultResponse(
        id=int(exam.id),
        course_id=int(exam.course_id),
        attempt_no=int(exam.attempt_no),
        submitted_at=_format_dt(exam.submitted_at),
        submit_reason=str(exam.submit_reason),
        correct_count=correct_count,
        total_count=total_count,
        points=correct_count * POINTS_PER_QUESTION,
        full_points=total_count * POINTS_PER_QUESTION,
        score_pct=float(exam.score_pct),
        pass_pct=int(exam.pass_pct),
        passed=bool(exam.passed),
        voided=exam.voided_at is not None,
        leave_count=int(exam.leave_count),
        answers_revealed=answers_revealed,
        items=result_items,
        relearn=relearn_items,
    )


# ========== Core Idempotent Finish Function (states.md §2) ==========


def _finish_exam_locked(
    db: Session,
    *,
    coach_course: CoachCourse,
    exam: Exam,
    reason: SubmitReason,
    now: datetime,
) -> bool:
    """Grade and finalize an exam while caller holds FOR UPDATE locks on coach_courses -> exams.

    Does NOT commit; caller commits or rolls back.
    Returns True if this call graded & finalized the exam, False if it was already submitted.
    """
    if reason not in VALID_SUBMIT_REASONS:
        raise ValueError(f"Unsupported submit reason: {reason!r}")

    if exam.submitted_at is not None:
        return False

    # R-35 & states.md §2: once deadline is reached, timeout applies with submitted_at = deadline_at.
    effective_reason: str = reason
    if reason == "timeout" or (reason == "manual" and now >= exam.deadline_at):
        effective_reason = "timeout"
        submitted_at = exam.deadline_at
    else:
        submitted_at = now

    items = list(
        db.scalars(
            select(ExamItem)
            .where(ExamItem.exam_id == exam.id)
            .order_by(ExamItem.seq.asc())
            .execution_options(populate_existing=True)
        ).all()
    )

    correct_count = 0
    wrong_items: list[ExamItem] = []
    for item in items:
        expected = sorted(str(k) for k in item.snapshot["answer"])
        actual = sorted(str(k) for k in item.chosen) if item.chosen else []
        is_correct = bool(actual) and actual == expected
        item.correct = is_correct
        if is_correct:
            correct_count += 1
        else:
            wrong_items.append(item)

    total_count = int(exam.total_count)
    # R-40: exact integer pass comparison (no float rounding).
    passed = (correct_count * 100) >= (int(exam.pass_pct) * total_count)
    score_pct = (Decimal(correct_count * 100) / Decimal(total_count)).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )

    # Atomically populate all 5 submit columns (exam_submit_ck).
    exam.submitted_at = submitted_at
    exam.submit_reason = effective_reason
    exam.correct_count = correct_count
    exam.score_pct = score_pct
    exam.passed = passed
    db.flush()

    # Transition coach_courses via centralized state machine (states.md §1).
    needs_relearn = transition_after_exam_submit(
        db,
        coach_course,
        passed=passed,
        score_pct=score_pct,
        submitted_at=submitted_at,
        now=now,
    )

    if needs_relearn:
        course = db.scalar(select(Course).where(Course.id == exam.course_id))
        relearn_mode = course.relearn_mode if course is not None else "linked"
        relearn_material_ids = _select_relearn_material_ids(
            db,
            course_id=int(exam.course_id),
            relearn_mode=relearn_mode,
            wrong_items=wrong_items,
        )
        new_round = int(coach_course.round)
        for mat_id in relearn_material_ids:
            db.add(
                RelearnTask(
                    exam_id=exam.id,
                    material_id=mat_id,
                    coach_id=exam.coach_id,
                    course_id=exam.course_id,
                    round=new_round,
                    cancelled_at=None,
                )
            )
        db.flush()
        # states.md §2 step 5: reset any stale progress rows left in new_round after an earlier void.
        reset_round_progress(
            db,
            coach_id=int(exam.coach_id),
            material_ids=relearn_material_ids,
            round_no=new_round,
            now=now,
        )

    return True


def finish_exam_with_status(
    db: Session,
    exam_id: int,
    reason: SubmitReason,
    now: datetime,
) -> tuple[ExamResultResponse, bool]:
    """Idempotently finish an exam in canonical lock order (coach_courses -> exams).

    Returns (ExamResultResponse, newly_finished: bool).
    """
    if reason not in VALID_SUBMIT_REASONS:
        raise ValueError(f"Unsupported submit reason: {reason!r}")

    exam_meta = db.execute(
        select(Exam.coach_id, Exam.course_id).where(Exam.id == exam_id)
    ).first()
    if exam_meta is None:
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")

    coach_id, course_id = int(exam_meta[0]), int(exam_meta[1])

    # Canonical lock order (states.md §2): ALWAYS lock coach_courses first, then exams.
    coach_course = get_coach_course(db, coach_id=coach_id, course_id=course_id, lock=True)
    if coach_course is None:
        db.rollback()
        raise AppError(ErrorCode.INVALID_STATE, "学习状态不存在")

    exam = db.scalar(
        select(Exam)
        .where(Exam.id == exam_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if exam is None:
        db.rollback()
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")

    newly_finished = _finish_exam_locked(
        db,
        coach_course=coach_course,
        exam=exam,
        reason=reason,
        now=now,
    )
    if newly_finished:
        db.commit()
        return build_exam_result(db, exam), True

    # Already submitted: release FOR UPDATE locks cleanly and return existing result.
    db.rollback()
    existing_exam = db.scalar(select(Exam).where(Exam.id == exam_id))
    if existing_exam is None:
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")
    return build_exam_result(db, existing_exam), False


def finish_exam(
    db: Session,
    exam_id: int,
    reason: SubmitReason,
    now: datetime,
) -> ExamResultResponse:
    """Single idempotent entrypoint for manual, timeout, and switch exam submission (states.md §2)."""
    result, _newly_finished = finish_exam_with_status(db, exam_id=exam_id, reason=reason, now=now)
    return result


# ========== On-Access Timeout Sweep Helpers ==========


def sweep_exam_if_expired(
    db: Session,
    *,
    exam_id: int,
    coach_id: int,
    now: datetime,
) -> bool:
    """If the coach's specific exam is open and past deadline_at, finalize it with reason='timeout'."""
    expired_id = db.scalar(
        select(Exam.id).where(
            Exam.id == exam_id,
            Exam.coach_id == coach_id,
            Exam.submitted_at.is_(None),
            Exam.deadline_at <= now,
        )
    )
    if expired_id is None:
        return False
    _res, newly_finished = finish_exam_with_status(
        db,
        exam_id=int(expired_id),
        reason="timeout",
        now=now,
    )
    return newly_finished


def sweep_coach_expired_exams(
    db: Session,
    *,
    coach_id: int,
    now: datetime,
) -> int:
    """Finalize any open expired exams owned by this coach (on-access timeout path, states.md §2)."""
    expired_ids = list(
        db.scalars(
            select(Exam.id)
            .where(
                Exam.coach_id == coach_id,
                Exam.submitted_at.is_(None),
                Exam.deadline_at <= now,
            )
            .order_by(Exam.deadline_at.asc(), Exam.id.asc())
        ).all()
    )
    swept = 0
    for eid in expired_ids:
        _res, newly_finished = finish_exam_with_status(
            db,
            exam_id=int(eid),
            reason="timeout",
            now=now,
        )
        if newly_finished:
            swept += 1
    return swept


# ========== Coach Endpoint Services (api.md §4) ==========


def submit_exam(
    db: Session,
    *,
    coach: Coach,
    exam_id: int,
    now: datetime,
    use_db_clock: bool = True,
) -> ExamResultResponse:
    """Handle POST /api/exams/{id}/submit (idempotent; falls back to timeout if past deadline)."""
    owned_id = db.scalar(
        select(Exam.id).where(
            Exam.id == exam_id,
            Exam.coach_id == coach.id,
        )
    )
    if owned_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")

    effective_now = resolve_effective_now(db, now=now, use_db_clock=use_db_clock)
    return finish_exam(db, exam_id=int(owned_id), reason="manual", now=effective_now)


def get_exam_result(
    db: Session,
    *,
    coach: Coach,
    exam_id: int,
    now: datetime,
    use_db_clock: bool = True,
) -> ExamResultResponse:
    """Handle GET /api/exams/{id}/result (sweeps if past deadline; 409 INVALID_STATE if active)."""
    exam = db.scalar(
        select(Exam).where(
            Exam.id == exam_id,
            Exam.coach_id == coach.id,
        )
    )
    if exam is None:
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")

    if exam.submitted_at is None:
        effective_now = resolve_effective_now(db, now=now, use_db_clock=use_db_clock)
        if effective_now >= exam.deadline_at:
            return finish_exam(db, exam_id=int(exam.id), reason="timeout", now=effective_now)
        raise AppError(ErrorCode.INVALID_STATE, "考试尚未交卷")

    return build_exam_result(db, exam)


def record_exam_event(
    db: Session,
    *,
    coach: Coach,
    exam_id: int,
    event_type: ExamEventType,
    now: datetime,
    use_db_clock: bool = True,
) -> ExamEventResponse:
    """Handle POST /api/exams/{id}/events (R-36, R-37, api.md §4).

    - Canonical lock order: coach_courses -> exams.
    - Consecutive `leave` events keep only the first unmatched `leave`.
    - `return` without a preceding unmatched `leave` is ignored.
    - Duration strictly > 5000 ms increments `leave_count`; reaching 3 auto-submits with reason='switch'.
    - If exam is already closed or past deadline_at (swept as 'timeout'), returns 409 EXAM_CLOSED.
    """
    exam_meta = db.execute(
        select(Exam.coach_id, Exam.course_id).where(
            Exam.id == exam_id,
            Exam.coach_id == coach.id,
        )
    ).first()
    if exam_meta is None:
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")

    coach_id, course_id = int(exam_meta[0]), int(exam_meta[1])
    effective_now = resolve_effective_now(db, now=now, use_db_clock=use_db_clock)

    # Canonical lock order (states.md §2): coach_courses -> exams.
    coach_course = get_coach_course(db, coach_id=coach_id, course_id=course_id, lock=True)
    if coach_course is None:
        db.rollback()
        raise AppError(ErrorCode.INVALID_STATE, "学习状态不存在")

    exam = db.scalar(
        select(Exam)
        .where(Exam.id == exam_id, Exam.coach_id == coach.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if exam is None:
        db.rollback()
        raise AppError(ErrorCode.NOT_FOUND, "考试不存在")

    if exam.submitted_at is not None:
        db.rollback()
        raise AppError(ErrorCode.EXAM_CLOSED, "考试已交卷或已到时")

    if effective_now >= exam.deadline_at:
        _finish_exam_locked(
            db,
            coach_course=coach_course,
            exam=exam,
            reason="timeout",
            now=effective_now,
        )
        db.commit()
        raise AppError(ErrorCode.EXAM_CLOSED, "考试已交卷或已到时")

    if event_type == "reconnect":
        db.add(
            ExamEvent(
                exam_id=exam.id,
                type="reconnect",
                at=effective_now,
                duration_ms=None,
                counted=False,
            )
        )
        db.commit()
        return ExamEventResponse(leave_count=int(exam.leave_count), closed=False)

    last_switch_event = db.scalar(
        select(ExamEvent)
        .where(
            ExamEvent.exam_id == exam.id,
            ExamEvent.type.in_(("leave", "return")),
        )
        .order_by(ExamEvent.id.desc())
        .limit(1)
    )

    if event_type == "leave":
        # api.md §4: consecutive leaves keep only the first.
        if last_switch_event is not None and last_switch_event.type == "leave":
            db.rollback()
            return ExamEventResponse(leave_count=int(exam.leave_count), closed=False)

        db.add(
            ExamEvent(
                exam_id=exam.id,
                type="leave",
                at=effective_now,
                duration_ms=None,
                counted=False,
            )
        )
        db.commit()
        return ExamEventResponse(leave_count=int(exam.leave_count), closed=False)

    # event_type == "return"
    # api.md §4: return without an unmatched leave is ignored.
    if last_switch_event is None or last_switch_event.type != "leave":
        db.rollback()
        return ExamEventResponse(leave_count=int(exam.leave_count), closed=False)

    duration_ms = _compute_duration_ms(last_switch_event.at, effective_now)
    counted = duration_ms > SWITCH_THRESHOLD_MS

    db.add(
        ExamEvent(
            exam_id=exam.id,
            type="return",
            at=effective_now,
            duration_ms=duration_ms,
            counted=counted,
        )
    )
    if counted:
        exam.leave_count = int(exam.leave_count) + 1
    db.flush()

    closed = False
    if int(exam.leave_count) >= MAX_SWITCH_LEAVES:
        _finish_exam_locked(
            db,
            coach_course=coach_course,
            exam=exam,
            reason="switch",
            now=effective_now,
        )
        closed = True

    db.commit()
    return ExamEventResponse(leave_count=int(exam.leave_count), closed=closed)


def list_course_exams(
    db: Session,
    *,
    coach: Coach,
    course_id: int,
    now: datetime,
    use_db_clock: bool = True,
) -> CourseExamListResponse:
    """Handle GET /api/courses/{id}/exams (api.md §4)."""
    course = db.scalar(select(Course).where(Course.id == course_id))
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    effective_now = resolve_effective_now(db, now=now, use_db_clock=use_db_clock)
    sweep_coach_expired_exams(db, coach_id=int(coach.id), now=effective_now)

    exams = list(
        db.scalars(
            select(Exam)
            .where(
                Exam.coach_id == coach.id,
                Exam.course_id == course_id,
                Exam.submitted_at.is_not(None),
            )
            .order_by(Exam.attempt_no.desc())
        ).all()
    )

    is_accessible = (
        db.scalar(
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
        is not None
    )
    if not is_accessible and not exams:
        has_open = (
            db.scalar(
                select(Exam.id).where(
                    Exam.coach_id == coach.id,
                    Exam.course_id == course_id,
                    Exam.submitted_at.is_(None),
                )
            )
            is not None
        )
        if not has_open:
            raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    return CourseExamListResponse(
        items=[
            CourseExamSummaryItem(
                id=int(exam.id),
                attempt_no=int(exam.attempt_no),
                submitted_at=_format_dt(exam.submitted_at),
                score_pct=float(exam.score_pct),
                passed=bool(exam.passed),
                submit_reason=str(exam.submit_reason),
                voided=exam.voided_at is not None,
            )
            for exam in exams
            if exam.submitted_at is not None
            and exam.score_pct is not None
            and exam.passed is not None
            and exam.submit_reason is not None
        ]
    )
