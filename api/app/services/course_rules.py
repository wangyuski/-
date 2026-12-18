"""Single canonical course publish validation, locking, and required-coach SQL matching.

Implements:
- R-12: Required-coach matching (branch, team, board; 'both' matches snowboard & ski; NULL board matches none).
- R-13: Preset course categories created automatically with every new course.
- R-31: Draw count bounds and >50% warning (DRAW_OVER_HALF).
- R-40: Effective pass percentage (course override or global default).
- R-45: All 7 publish blocker checks via the single canonical publish_blockers(db, course_id) function.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Text, and_, exists, func, literal, or_, select
from sqlalchemy.orm import Session

from app.errors import AppError, ErrorCode
from app.models import (
    AppSetting,
    Coach,
    Course,
    CourseCategory,
    CourseTarget,
    Material,
    Question,
)

# R-13 preset categories for every newly created course (ordered by sort)
PRESET_COURSE_CATEGORIES: tuple[tuple[str, int], ...] = (
    ("教学理论", 1),
    ("滑行技术", 2),
    ("安全规范", 3),
)

VALID_RELEARN_MODES = frozenset({"linked", "full"})
VALID_REVEAL_POLICIES = frozenset({"after_pass", "on_fail"})
VALID_TARGET_BOARDS = frozenset({"snowboard", "ski"})

# Canonical blocker reason codes (api.md §5)
BLOCKER_NO_PASS_PCT = "NO_PASS_PCT"
BLOCKER_NO_DRAW_COUNT = "NO_DRAW_COUNT"
BLOCKER_NO_DURATION = "NO_DURATION"
BLOCKER_NOT_ENOUGH_QUESTIONS = "NOT_ENOUGH_QUESTIONS"
BLOCKER_NO_MATERIAL = "NO_MATERIAL"
BLOCKER_CATEGORY_WITHOUT_MATERIAL = "CATEGORY_WITHOUT_MATERIAL"
BLOCKER_NO_TARGET = "NO_TARGET"

# Canonical non-blocking warning codes (api.md §5, R-31)
WARNING_DRAW_OVER_HALF = "DRAW_OVER_HALF"


def _as_text_expr(value: Any) -> Any:
    """Wrap raw Python values as SQL TEXT literals; leave SQLAlchemy column expressions intact."""
    if value is None or isinstance(value, str):
        return literal(value, type_=Text)
    return value


def get_or_create_app_settings(
    db: Session,
    *,
    lock_mode: str | None = None,
) -> AppSetting:
    """Fetch the singleton app_settings row, optionally acquiring FOR SHARE or FOR UPDATE lock.

    Canonical lock order across the codebase: app_settings -> courses (ORDER BY id ASC).
    """
    stmt = select(AppSetting).where(AppSetting.id.is_(True))
    if lock_mode == "update":
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    elif lock_mode == "share":
        stmt = stmt.with_for_update(read=True).execution_options(populate_existing=True)
    elif lock_mode is not None:
        raise ValueError(f"Unsupported lock_mode: {lock_mode}")

    setting = db.scalar(stmt)
    if setting is not None:
        return setting

    # Defensive fallback if app_settings row was somehow missing
    setting = AppSetting(id=True, default_pass_pct=None)
    db.add(setting)
    db.flush()
    if lock_mode is not None:
        refetched = db.scalar(stmt)
        if refetched is not None:
            return refetched
    return setting


def lock_course(
    db: Session,
    course_id: int,
    *,
    lock_settings: bool = True,
) -> Course | None:
    """Lock a course row with SELECT ... FOR UPDATE (after optional FOR SHARE on app_settings).

    Acquiring FOR SHARE on app_settings before FOR UPDATE on courses prevents concurrent
    updates to global default_pass_pct and course publishing from bypassing R-45 or deadlocking.
    """
    if lock_settings:
        get_or_create_app_settings(db, lock_mode="share")

    return db.scalar(
        select(Course)
        .where(Course.id == course_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def create_preset_categories(
    db: Session,
    course_id: int,
    *,
    now: datetime | None = None,
) -> list[CourseCategory]:
    """Create the 3 preset categories (R-13) for a newly created course."""
    categories: list[CourseCategory] = []
    for name, sort in PRESET_COURSE_CATEGORIES:
        kwargs: dict[str, Any] = {
            "course_id": course_id,
            "name": name,
            "sort": sort,
            "active": True,
        }
        if now is not None:
            kwargs["created_at"] = now
        cat = CourseCategory(**kwargs)
        db.add(cat)
        categories.append(cat)
    db.flush()
    return categories


def effective_pass_pct(course: Course, default_pass_pct: int | None) -> int | None:
    """Resolve effective pass percentage for a course (R-40)."""
    return course.pass_pct if course.pass_pct is not None else default_pass_pct


def count_active_questions(db: Session, course_id: int) -> int:
    """Count enabled ('active') questions belonging to a course."""
    return int(
        db.scalar(
            select(func.count(Question.id)).where(
                Question.course_id == course_id,
                Question.status == "active",
            )
        )
        or 0
    )


def course_warnings(draw_count: int | None, active_question_count: int) -> list[str]:
    """Compute non-blocking course configuration warnings (R-31)."""
    warnings: list[str] = []
    if (
        draw_count is not None
        and active_question_count > 0
        and draw_count * 2 > active_question_count
    ):
        warnings.append(WARNING_DRAW_OVER_HALF)
    return warnings


def publish_blockers(db: Session, course_id: int) -> list[str]:
    """Single canonical publish-rule validator returning exact blocker codes (R-45, api.md §5).

    Checks all 7 blocker conditions against the current transaction state:
    1. NO_PASS_PCT: effective pass_pct (course.pass_pct or app_settings.default_pass_pct) is NULL
    2. NO_DRAW_COUNT: course.draw_count is NULL
    3. NO_DURATION: course.duration_min is NULL
    4. NOT_ENOUGH_QUESTIONS: active question count < draw_count (or 0 active questions)
    5. NO_MATERIAL: zero published materials in the course
    6. CATEGORY_WITHOUT_MATERIAL: any category referenced by active questions has no published material
    7. NO_TARGET: zero course_targets rows for the course
    """
    pending_course = db.identity_map.get((Course, (course_id,), None))
    # Avoid tripping PostgreSQL course_publish_ck when checking an in-memory mutation
    # that sets draw_count or duration_min to NULL on an already-published course.
    can_flush = True
    if isinstance(pending_course, Course) and pending_course.published:
        if pending_course.draw_count is None or pending_course.duration_min is None:
            can_flush = False

    if can_flush:
        db.flush()

    with db.no_autoflush:
        course = (
            pending_course
            if isinstance(pending_course, Course)
            else db.scalar(select(Course).where(Course.id == course_id))
        )
        if course is None:
            return []

        setting = db.scalar(select(AppSetting).where(AppSetting.id.is_(True)))
        default_pct = setting.default_pass_pct if setting is not None else None

        blockers: list[str] = []

        # 1. Effective pass percentage (R-40, R-45)
        if effective_pass_pct(course, default_pct) is None:
            blockers.append(BLOCKER_NO_PASS_PCT)

        # 2. Draw count set (D-02, R-45)
        if course.draw_count is None:
            blockers.append(BLOCKER_NO_DRAW_COUNT)

        # 3. Duration set (D-02, R-45)
        if course.duration_min is None:
            blockers.append(BLOCKER_NO_DURATION)

        # 4. Active question count >= draw_count (and at least 1 active question) (R-31, R-45)
        active_q_count = count_active_questions(db, course_id)
        if (
            course.draw_count is not None and active_q_count < course.draw_count
        ) or active_q_count == 0:
            blockers.append(BLOCKER_NOT_ENOUGH_QUESTIONS)

        # 5. At least 1 published material (R-45)
        published_material_count = int(
            db.scalar(
                select(func.count(Material.id)).where(
                    Material.course_id == course_id,
                    Material.status == "published",
                )
            )
            or 0
        )
        if published_material_count == 0:
            blockers.append(BLOCKER_NO_MATERIAL)

        # 6. Every category referenced by active questions has >= 1 published material (R-45)
        active_q_cat_ids = set(
            db.scalars(
                select(Question.category_id)
                .where(Question.course_id == course_id, Question.status == "active")
                .distinct()
            ).all()
        )
        if active_q_cat_ids:
            published_mat_cat_ids = set(
                db.scalars(
                    select(Material.category_id)
                    .where(Material.course_id == course_id, Material.status == "published")
                    .distinct()
                ).all()
            )
            if not active_q_cat_ids.issubset(published_mat_cat_ids):
                blockers.append(BLOCKER_CATEGORY_WITHOUT_MATERIAL)

        # 7. At least 1 course_targets row (D-05, R-45)
        target_count = int(
            db.scalar(
                select(func.count(CourseTarget.id)).where(CourseTarget.course_id == course_id)
            )
            or 0
        )
        if target_count == 0:
            blockers.append(BLOCKER_NO_TARGET)

        return blockers


def enforce_published_course_rules(
    db: Session,
    course_id: int,
    *,
    message: str = "操作会破坏已发布课程的发布条件",
) -> None:
    """Enforce R-45 on an already-published course after an in-transaction mutation.

    If the course is published and publish_blockers(db, course_id) returns any blockers,
    rolls back the current transaction and raises 409 COURSE_RULE_VIOLATED.
    """
    pending_course = db.identity_map.get((Course, (course_id,), None))
    with db.no_autoflush:
        course = (
            pending_course
            if isinstance(pending_course, Course)
            else db.scalar(select(Course).where(Course.id == course_id))
        )
    if course is None or not course.published:
        return

    blockers = publish_blockers(db, course_id)
    if blockers:
        db.rollback()
        raise AppError(
            ErrorCode.COURSE_RULE_VIOLATED,
            message,
            details={"reasons": blockers},
        )


def coach_loginable_clause(
    *,
    phone_hmac_col: Any = Coach.phone_hmac,
    status_col: Any = Coach.status,
) -> ColumnElement[bool]:
    """Reusable SQL predicate for loginable coaches (R-03): has phone and not disabled."""
    return and_(phone_hmac_col.is_not(None), status_col != "disabled")


def course_target_row_matches_coach(
    *,
    target_model: Any = CourseTarget,
    branch_expr: Any = Coach.branch,
    team_expr: Any = Coach.team,
    board_expr: Any = Coach.board,
) -> ColumnElement[bool]:
    """R-12 predicate for one course_targets row matching a coach.

    - Within one row: all non-null conditions AND together; all 3 null = all staff.
    - Coach board='both' matches both 'snowboard' and 'ski'.
    - Coach board IS NULL matches NO non-null board condition (matches only when target.board IS NULL).
    """
    b_expr = _as_text_expr(branch_expr)
    t_expr = _as_text_expr(team_expr)
    bd_expr = _as_text_expr(board_expr)

    return and_(
        or_(target_model.branch.is_(None), b_expr == target_model.branch),
        or_(target_model.team.is_(None), t_expr == target_model.team),
        or_(
            target_model.board.is_(None),
            bd_expr == target_model.board,
            bd_expr == "both",
        ),
    )


def coach_matches_course_targets(
    course_id: int | ColumnElement[Any],
    *,
    branch_expr: Any = Coach.branch,
    team_expr: Any = Coach.team,
    board_expr: Any = Coach.board,
) -> ColumnElement[bool]:
    """Reusable SQL EXISTS predicate matching a coach against a course's targets (R-12).

    Usable in:
    - Target matched coach counting (course_id=int, Coach columns)
    - Coach-side course visibility (course_id=Course.id, coach.branch/team/board literals)
    - Dashboard and unqualified queries (course_id=int or Course.id, Coach columns)
    """
    return exists(
        select(1).where(
            CourseTarget.course_id == course_id,
            course_target_row_matches_coach(
                target_model=CourseTarget,
                branch_expr=branch_expr,
                team_expr=team_expr,
                board_expr=board_expr,
            ),
        )
    )


def coach_has_any_required_published_course(
    *,
    branch_expr: Any = Coach.branch,
    team_expr: Any = Coach.team,
    board_expr: Any = Coach.board,
) -> ColumnElement[bool]:
    """Reusable SQL EXISTS predicate: coach is required for at least one published course."""
    return exists(
        select(1)
        .select_from(Course)
        .join(CourseTarget, CourseTarget.course_id == Course.id)
        .where(
            Course.published.is_(True),
            course_target_row_matches_coach(
                target_model=CourseTarget,
                branch_expr=branch_expr,
                team_expr=team_expr,
                board_expr=board_expr,
            ),
        )
    )


def count_matched_coaches(db: Session, course_id: int) -> int:
    """Count loginable coaches matching a course's required targets (R-03, R-12)."""
    return int(
        db.scalar(
            select(func.count(Coach.id)).where(
                coach_loginable_clause(),
                coach_matches_course_targets(course_id),
            )
        )
        or 0
    )
