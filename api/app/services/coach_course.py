"""Centralized state-machine manager for coach_courses.stage (states.md §1, R-24, R-38, R-41, R-43).

All transitions of `coach_courses.stage` MUST go through this module so state invariants
and locking order remain consistent across learning (T-12), exam start (T-15),
exam submit/relearn (T-16), and exam void (T-17).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.errors import AppError, ErrorCode
from app.models import CoachCourse, Material, Progress, RelearnTask

STAGE_LEARNING = "learning"
STAGE_EXAM_READY = "exam_ready"
STAGE_IN_EXAM = "in_exam"
STAGE_RELEARNING = "relearning"

VALID_STAGES = frozenset(
    {
        STAGE_LEARNING,
        STAGE_EXAM_READY,
        STAGE_IN_EXAM,
        STAGE_RELEARNING,
    }
)


def get_coach_course(
    db: Session,
    *,
    coach_id: int,
    course_id: int,
    lock: bool = False,
) -> CoachCourse | None:
    """Fetch an existing coach_courses row, optionally locking it with SELECT ... FOR UPDATE."""
    stmt = select(CoachCourse).where(
        CoachCourse.coach_id == coach_id,
        CoachCourse.course_id == course_id,
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return db.scalar(stmt)


def get_or_create_coach_course(
    db: Session,
    *,
    coach_id: int,
    course_id: int,
    now: datetime,
    lock: bool = True,
) -> CoachCourse:
    """Ensure a coach_courses row exists (round=1, stage='learning') in a concurrency-safe manner."""
    insert_stmt = (
        pg_insert(CoachCourse)
        .values(
            coach_id=coach_id,
            course_id=course_id,
            round=1,
            stage=STAGE_LEARNING,
            updated_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=[CoachCourse.coach_id, CoachCourse.course_id],
        )
    )
    db.execute(insert_stmt)
    coach_course = get_coach_course(db, coach_id=coach_id, course_id=course_id, lock=lock)
    if coach_course is None:
        raise RuntimeError(
            f"Failed to fetch coach_courses row after upsert for coach={coach_id}, course={course_id}"
        )
    return coach_course


def get_required_material_ids(db: Session, coach_course: CoachCourse) -> list[int]:
    """Return currently published required material IDs for the coach's current round (R-24).

    - Round 1: all currently published materials of the course.
    - Round >= 2: active (non-cancelled) relearn_tasks for (coach_id, course_id, round)
      whose material is currently published. Archived/non-published relearn materials
      count as completed per R-24 and are therefore excluded from remaining requirements.
    """
    if coach_course.round == 1:
        stmt = (
            select(Material.id)
            .where(
                Material.course_id == coach_course.course_id,
                Material.status == "published",
            )
            .order_by(Material.sort.asc(), Material.id.asc())
        )
        return list(db.scalars(stmt).all())

    stmt = (
        select(Material.id)
        .join(RelearnTask, RelearnTask.material_id == Material.id)
        .where(
            RelearnTask.coach_id == coach_course.coach_id,
            RelearnTask.course_id == coach_course.course_id,
            RelearnTask.round == coach_course.round,
            RelearnTask.cancelled_at.is_(None),
            Material.status == "published",
        )
        .order_by(Material.sort.asc(), Material.id.asc())
    )
    return list(db.scalars(stmt).all())


def get_incomplete_required_material_ids(db: Session, coach_course: CoachCourse) -> list[int]:
    """Return required published material IDs not yet completed in the current round (R-24)."""
    if coach_course.round == 1:
        stmt = (
            select(Material.id)
            .outerjoin(
                Progress,
                and_(
                    Progress.coach_id == coach_course.coach_id,
                    Progress.material_id == Material.id,
                    Progress.round == 1,
                ),
            )
            .where(
                Material.course_id == coach_course.course_id,
                Material.status == "published",
                Progress.completed_at.is_(None),
            )
            .order_by(Material.sort.asc(), Material.id.asc())
        )
        return list(db.scalars(stmt).all())

    stmt = (
        select(Material.id)
        .join(RelearnTask, RelearnTask.material_id == Material.id)
        .outerjoin(
            Progress,
            and_(
                Progress.coach_id == RelearnTask.coach_id,
                Progress.material_id == RelearnTask.material_id,
                Progress.round == RelearnTask.round,
            ),
        )
        .where(
            RelearnTask.coach_id == coach_course.coach_id,
            RelearnTask.course_id == coach_course.course_id,
            RelearnTask.round == coach_course.round,
            RelearnTask.cancelled_at.is_(None),
            Material.status == "published",
            Progress.completed_at.is_(None),
        )
        .order_by(Material.sort.asc(), Material.id.asc())
    )
    return list(db.scalars(stmt).all())


def is_round_materials_complete(db: Session, coach_course: CoachCourse) -> bool:
    """Return True iff all required materials for the current round are complete (R-24)."""
    if coach_course.round == 1:
        published_count = int(
            db.scalar(
                select(func.count(Material.id)).where(
                    Material.course_id == coach_course.course_id,
                    Material.status == "published",
                )
            )
            or 0
        )
        if published_count == 0:
            return False
        return len(get_incomplete_required_material_ids(db, coach_course)) == 0

    # Round >= 2: archived materials in relearn_tasks count as completed (R-24),
    # so zero incomplete published relearn materials means the relearn list is satisfied.
    return len(get_incomplete_required_material_ids(db, coach_course)) == 0


def maybe_unlock_exam(db: Session, coach_course: CoachCourse, *, now: datetime) -> bool:
    """Transition learning/relearning -> exam_ready when all required round materials are complete.

    Caller MUST hold FOR UPDATE lock on `coach_course` and manage transaction commit.
    Returns True if a stage transition occurred.
    """
    if coach_course.stage not in (STAGE_LEARNING, STAGE_RELEARNING):
        return False

    if not is_round_materials_complete(db, coach_course):
        return False

    coach_course.stage = STAGE_EXAM_READY
    coach_course.updated_at = now
    db.flush()
    return True


def recheck_ready_before_exam(
    db: Session,
    coach_course: CoachCourse,
    *,
    now: datetime,
) -> list[int]:
    """Pre-exam R-24 recheck (states.md §1).

    Caller MUST hold FOR UPDATE lock on `coach_course`.
    - If stage == 'relearning' and all remaining relearn materials are complete (e.g. archived),
      unlocks stage to 'exam_ready' first.
    - If stage == 'exam_ready' and round == 1 and passed_at IS NULL and newly published
      materials are incomplete, reverts stage from 'exam_ready' back to 'learning' and
      returns the missing material IDs so the caller can commit the revert and raise
      409 MATERIALS_INCOMPLETE (with details.material_ids).
    - Returns an empty list when all required materials for the exam are complete.
    """
    if coach_course.stage == STAGE_RELEARNING:
        maybe_unlock_exam(db, coach_course, now=now)

    if coach_course.stage == STAGE_EXAM_READY:
        if coach_course.round == 1 and coach_course.passed_at is None:
            missing_ids = get_incomplete_required_material_ids(db, coach_course)
            if missing_ids:
                coach_course.stage = STAGE_LEARNING
                coach_course.updated_at = now
                db.flush()
                return missing_ids
        return []

    return get_incomplete_required_material_ids(db, coach_course)


def transition_to_in_exam(
    db: Session,
    coach_course: CoachCourse,
    *,
    now: datetime,
) -> None:
    """Transition exam_ready -> in_exam (states.md §1). Caller holds FOR UPDATE lock."""
    if coach_course.stage != STAGE_EXAM_READY:
        raise AppError(ErrorCode.INVALID_STATE, "当前学习状态不可开考")
    coach_course.stage = STAGE_IN_EXAM
    coach_course.updated_at = now
    db.flush()


def transition_after_exam_submit(
    db: Session,
    coach_course: CoachCourse,
    *,
    passed: bool,
    score_pct: Decimal,
    submitted_at: datetime,
    now: datetime,
) -> bool:
    """Transition in_exam -> exam_ready or relearning upon exam submission (states.md §1).

    Caller holds FOR UPDATE lock on `coach_course`.
    Updates `best_pct` and `passed_at` (preserving earliest pass timestamp per R-43).
    Returns True iff the coach entered a new `relearning` round (caller must write relearn_tasks).
    """
    if coach_course.stage != STAGE_IN_EXAM:
        raise AppError(ErrorCode.INVALID_STATE, "当前不在考试状态，无法结算课程状态")

    if coach_course.best_pct is None or score_pct > coach_course.best_pct:
        coach_course.best_pct = score_pct

    needs_relearn = False
    if passed:
        if coach_course.passed_at is None:
            coach_course.passed_at = submitted_at
        coach_course.stage = STAGE_EXAM_READY
    elif coach_course.passed_at is not None:
        # R-43: already passed previously -> failing a retake does not require relearning
        coach_course.stage = STAGE_EXAM_READY
    else:
        # R-41: failed before passing -> advance round and lock exam into relearning
        coach_course.round += 1
        coach_course.stage = STAGE_RELEARNING
        needs_relearn = True

    coach_course.updated_at = now
    db.flush()
    return needs_relearn


def transition_after_exam_void(
    db: Session,
    coach_course: CoachCourse,
    *,
    restored_round: int,
    best_pct: Decimal | None,
    passed_at: datetime | None,
    now: datetime,
) -> None:
    """Transition relearning/exam_ready -> exam_ready when voiding the latest exam (states.md §1, §2).

    Caller holds FOR UPDATE lock on `coach_course`.
    """
    if coach_course.stage not in (STAGE_RELEARNING, STAGE_EXAM_READY):
        raise AppError(ErrorCode.INVALID_STATE, "当前状态不允许作废考试")
    if restored_round < 1:
        raise ValueError("restored_round must be >= 1")

    coach_course.round = restored_round
    coach_course.stage = STAGE_EXAM_READY
    coach_course.best_pct = best_pct
    coach_course.passed_at = passed_at
    coach_course.updated_at = now
    db.flush()


def reset_round_progress(
    db: Session,
    *,
    coach_id: int,
    material_ids: Sequence[int],
    round_no: int,
    now: datetime,
) -> int:
    """Zero out existing progress rows when re-entering a round after a prior void (states.md §2 step 5)."""
    ids = list(material_ids)
    if not ids:
        return 0
    result = db.execute(
        update(Progress)
        .where(
            Progress.coach_id == coach_id,
            Progress.round == round_no,
            Progress.material_id.in_(ids),
        )
        .values(
            max_pos_sec=Decimal("0"),
            last_pos_sec=Decimal("0"),
            last_beat_at=None,
            opened_at=now,
            completed_at=None,
        )
    )
    db.flush()
    return int(result.rowcount or 0)
