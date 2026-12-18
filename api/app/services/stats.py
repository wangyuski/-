"""Admin dashboard statistics, unqualified list, and canonical scoped query builders (T-18).

Implements:
- R-03: Only loginable coaches (has phone and not disabled) enter required denominators.
- R-08: All scope filtering delegates exclusively to `app.services.scope.apply_coach_scope`.
- R-09: JSON responses always mask phone numbers (`138****1234`).
- R-12: Required-coach matching delegates exclusively to `app.services.course_rules`.
- api.md §6 "看板口径":
  - `coach_count`: distinct loginable coaches in scope required for the course
    (or at least one published course when `course_id` is omitted).
  - `learning_rate`: proportion of round-1-learning-completed coaches (or coach x course pairs
    across published courses when `course_id` is omitted).
  - `pass_rate`: proportion of passed (`passed_at IS NOT NULL`) coaches (or coach x course pairs
    when `course_id` is omitted).
  - `relearning_count`: distinct coaches currently in `relearning`.
  - `active_7d`: distinct required coaches with learning activity or non-voided exam submission
    within the last 7 days.
- Voided exams (`voided_at IS NOT NULL`) are strictly excluded from all statistics.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, and_, func, literal, or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import AdminUser, Coach, CoachCourse, Course, Exam, Material, Progress
from app.services.coach_course import (
    STAGE_LEARNING,
    STAGE_RELEARNING,
    VALID_STAGES,
)
from app.services.course_rules import coach_loginable_clause, coach_matches_course_targets
from app.services.crypto import compute_phone_hmac, mask_encrypted_phone
from app.services.roster import (
    VALID_COACH_STATUSES,
    VALID_LOGIN_STATES,
    is_valid_phone,
)
from app.services.scope import apply_coach_scope, format_scope_label

BOARD_FILTER_VALUES = frozenset({"snowboard", "ski", "both", "unknown"})
ACTIVE_WINDOW_DAYS = 7


# ========== Response Schemas ==========


class BranchDashboardRow(BaseModel):
    """Per-branch summary metrics for the admin dashboard (pages.md §3)."""

    model_config = ConfigDict(extra="forbid")

    branch: str
    coach_count: int
    learning_rate: float
    pass_rate: float
    relearning_count: int
    active_7d: int


class TeamDashboardRow(BaseModel):
    """Per-(branch, team) summary metrics for the admin dashboard (pages.md §3)."""

    model_config = ConfigDict(extra="forbid")

    branch: str
    team: str | None
    coach_count: int
    learning_rate: float
    pass_rate: float
    relearning_count: int
    active_7d: int


class DashboardResponse(BaseModel):
    """Response for GET /api/admin/dashboard (api.md §6, pages.md §3)."""

    model_config = ConfigDict(extra="forbid")

    coach_count: int
    learning_rate: float
    pass_rate: float
    relearning_count: int
    active_7d: int
    scope: str
    course_id: int | None
    course_name: str | None
    updated_at: str
    by_branch: list[BranchDashboardRow]
    by_team: list[TeamDashboardRow]


class UnqualifiedCoachItem(BaseModel):
    """Single row in GET /api/admin/unqualified (api.md §6)."""

    model_config = ConfigDict(extra="forbid")

    coach_id: int
    name: str
    phone_masked: str | None
    branch: str
    team: str | None
    stage: str
    best_pct: float | None
    attempts: int


class UnqualifiedListResponse(BaseModel):
    """Paginated response for GET /api/admin/unqualified (api.md §1, §6)."""

    model_config = ConfigDict(extra="forbid")

    items: list[UnqualifiedCoachItem]
    total: int
    page: int
    page_size: int


# ========== Filter Specs ==========


@dataclass(frozen=True)
class AdminCoachFilters:
    """Validated filter specification for admin coach list/export queries."""

    branch: str | None = None
    team: str | None = None
    board: str | None = None
    status: str | None = None
    login_state: str | None = None
    q: str | None = None


@dataclass(frozen=True)
class UnqualifiedFilters:
    """Validated filter specification for admin unqualified list/export queries."""

    course_id: int
    branch: str | None = None
    team: str | None = None
    stage: str | None = None
    q: str | None = None


@dataclass(frozen=True)
class _RequiredPair:
    coach_id: int
    branch: str
    team: str | None
    course_id: int
    completed_round1: bool
    passed: bool
    relearning: bool


# ========== Helpers ==========


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _format_dt(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _decimal_to_float(val: Decimal | float | None) -> float | None:
    if val is None:
        return None
    return float(val)


def _compute_group_metrics(
    pairs: list[_RequiredPair],
    active_coach_ids: set[int],
) -> tuple[int, float, float, int, int]:
    """Compute (coach_count, learning_rate, pass_rate, relearning_count, active_7d)."""
    if not pairs:
        return 0, 0.0, 0.0, 0, 0

    coach_ids = {p.coach_id for p in pairs}
    coach_count = len(coach_ids)
    pair_count = len(pairs)
    learned_count = sum(1 for p in pairs if p.completed_round1)
    passed_count = sum(1 for p in pairs if p.passed)
    relearning_count = len({p.coach_id for p in pairs if p.relearning})
    active_7d = len(coach_ids & active_coach_ids)

    learning_rate = round(learned_count / pair_count, 4) if pair_count > 0 else 0.0
    pass_rate = round(passed_count / pair_count, 4) if pair_count > 0 else 0.0
    return coach_count, learning_rate, pass_rate, relearning_count, active_7d


# ========== Filter Validation & Canonical Query Builders ==========


def validate_coach_filters(
    *,
    branch: str | None = None,
    team: str | None = None,
    board: str | None = None,
    status: str | None = None,
    login_state: str | None = None,
    q: str | None = None,
) -> AdminCoachFilters:
    """Validate coach list/export filter parameters identically to GET /api/admin/coaches."""
    clean_board = _clean_optional_str(board)
    if clean_board is not None and clean_board not in BOARD_FILTER_VALUES:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "板型筛选值无效",
            details={
                "fields": [
                    {
                        "field": "board",
                        "reason": "板型必须为 snowboard、ski、both 或 unknown",
                    }
                ]
            },
        )

    clean_status = _clean_optional_str(status)
    if clean_status is not None and clean_status not in VALID_COACH_STATUSES:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "状态筛选值无效",
            details={
                "fields": [
                    {"field": "status", "reason": "状态必须为 active、leave 或 disabled"}
                ]
            },
        )

    clean_login_state = _clean_optional_str(login_state)
    if clean_login_state is not None and clean_login_state not in VALID_LOGIN_STATES:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "登录状态筛选值无效",
            details={
                "fields": [
                    {
                        "field": "login_state",
                        "reason": "login_state 必须为 ok、no_phone、disabled 或 no_pin",
                    }
                ]
            },
        )

    return AdminCoachFilters(
        branch=_clean_optional_str(branch),
        team=_clean_optional_str(team),
        board=clean_board,
        status=clean_status,
        login_state=clean_login_state,
        q=_clean_optional_str(q),
    )


def build_admin_coaches_query(
    admin: AdminUser,
    *,
    filters: AdminCoachFilters,
    phone_hmac_key: str,
) -> tuple[Select[Any], Select[Any]]:
    """Build canonical R-08 scoped (count_stmt, list_stmt) matching GET /api/admin/coaches."""
    conditions: list[Any] = []

    if filters.board is not None:
        if filters.board == "unknown":
            conditions.append(Coach.board.is_(None))
        else:
            conditions.append(Coach.board == filters.board)

    if filters.status is not None:
        conditions.append(Coach.status == filters.status)

    if filters.login_state is not None:
        if filters.login_state == "disabled":
            conditions.append(Coach.status == "disabled")
        elif filters.login_state == "no_phone":
            conditions.append(and_(Coach.status != "disabled", Coach.phone_hmac.is_(None)))
        elif filters.login_state == "no_pin":
            conditions.append(
                and_(
                    Coach.status != "disabled",
                    Coach.phone_hmac.is_not(None),
                    Coach.pin_hash.is_(None),
                )
            )
        else:  # "ok"
            conditions.append(
                and_(
                    Coach.status != "disabled",
                    Coach.phone_hmac.is_not(None),
                    Coach.pin_hash.is_not(None),
                )
            )

    if filters.q is not None:
        pattern = f"%{filters.q}%"
        search_clauses: list[Any] = [
            Coach.name.ilike(pattern),
            Coach.staff_no.ilike(pattern),
            Coach.phone_last4.ilike(pattern),
        ]
        if is_valid_phone(filters.q):
            search_clauses.append(
                Coach.phone_hmac == compute_phone_hmac(filters.q, phone_hmac_key)
            )
        conditions.append(or_(*search_clauses))

    count_stmt = apply_coach_scope(
        select(func.count(Coach.id)),
        admin,
        req_branch=filters.branch,
        req_team=filters.team,
    )
    list_stmt = apply_coach_scope(
        select(Coach).order_by(Coach.id.asc()),
        admin,
        req_branch=filters.branch,
        req_team=filters.team,
    )
    if conditions:
        count_stmt = count_stmt.where(*conditions)
        list_stmt = list_stmt.where(*conditions)

    return count_stmt, list_stmt


def validate_unqualified_filters(
    *,
    course_id: int,
    branch: str | None = None,
    team: str | None = None,
    stage: str | None = None,
    q: str | None = None,
) -> UnqualifiedFilters:
    """Validate filter parameters for GET /api/admin/unqualified and unqualified.xlsx."""
    clean_stage = _clean_optional_str(stage)
    if clean_stage is not None and clean_stage not in VALID_STAGES:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "学习阶段筛选值无效",
            details={
                "fields": [
                    {
                        "field": "stage",
                        "reason": "stage 必须为 learning、exam_ready、in_exam 或 relearning",
                    }
                ]
            },
        )

    return UnqualifiedFilters(
        course_id=course_id,
        branch=_clean_optional_str(branch),
        team=_clean_optional_str(team),
        stage=clean_stage,
        q=_clean_optional_str(q),
    )


def build_unqualified_query(
    admin: AdminUser,
    *,
    filters: UnqualifiedFilters,
    phone_hmac_key: str,
) -> tuple[Select[Any], Select[Any]]:
    """Build canonical R-08 scoped (count_stmt, list_stmt) shared by unqualified list & export.

    - Includes loginable coaches required for `filters.course_id` (R-03, R-12) who have NOT passed
      (`coach_courses.passed_at IS NULL`), including coaches who have NEVER opened the course
      (via LEFT OUTER JOIN on `coach_courses`).
    - Computes `attempts` and `best_pct` strictly from submitted, non-voided exams so voided exams
      never enter any statistic.
    """
    exam_stats = (
        select(
            Exam.coach_id.label("coach_id"),
            func.count(Exam.id).label("attempts"),
            func.max(Exam.score_pct).label("best_pct"),
        )
        .where(
            Exam.course_id == filters.course_id,
            Exam.submitted_at.is_not(None),
            Exam.voided_at.is_(None),
        )
        .group_by(Exam.coach_id)
        .subquery("unqualified_exam_stats")
    )

    stage_expr = func.coalesce(CoachCourse.stage, literal(STAGE_LEARNING))

    conditions: list[Any] = [
        coach_loginable_clause(),
        coach_matches_course_targets(filters.course_id),
        CoachCourse.passed_at.is_(None),
    ]

    if filters.stage is not None:
        conditions.append(stage_expr == filters.stage)

    if filters.q is not None:
        pattern = f"%{filters.q}%"
        search_clauses: list[Any] = [
            Coach.name.ilike(pattern),
            Coach.staff_no.ilike(pattern),
            Coach.phone_last4.ilike(pattern),
        ]
        if is_valid_phone(filters.q):
            search_clauses.append(
                Coach.phone_hmac == compute_phone_hmac(filters.q, phone_hmac_key)
            )
        conditions.append(or_(*search_clauses))

    count_stmt = (
        select(func.count(Coach.id))
        .select_from(Coach)
        .outerjoin(
            CoachCourse,
            and_(
                CoachCourse.coach_id == Coach.id,
                CoachCourse.course_id == filters.course_id,
            ),
        )
    )
    count_stmt = apply_coach_scope(
        count_stmt,
        admin,
        req_branch=filters.branch,
        req_team=filters.team,
    ).where(*conditions)

    list_stmt = (
        select(
            Coach,
            stage_expr.label("stage"),
            exam_stats.c.best_pct.label("best_pct"),
            func.coalesce(exam_stats.c.attempts, 0).label("attempts"),
        )
        .select_from(Coach)
        .outerjoin(
            CoachCourse,
            and_(
                CoachCourse.coach_id == Coach.id,
                CoachCourse.course_id == filters.course_id,
            ),
        )
        .outerjoin(exam_stats, exam_stats.c.coach_id == Coach.id)
        .order_by(Coach.branch.asc(), Coach.team.asc().nullslast(), Coach.id.asc())
    )
    list_stmt = apply_coach_scope(
        list_stmt,
        admin,
        req_branch=filters.branch,
        req_team=filters.team,
    ).where(*conditions)

    return count_stmt, list_stmt


# ========== Dashboard & Unqualified Services ==========


def get_dashboard_stats(
    db: Session,
    *,
    admin: AdminUser,
    course_id: int | None,
    branch: str | None,
    team: str | None,
    now: datetime,
) -> DashboardResponse:
    """Compute R-08 scoped dashboard metrics strictly per api.md §6 '看板口径'."""
    clean_branch = _clean_optional_str(branch)
    clean_team = _clean_optional_str(team)

    selected_course: Course | None = None
    if course_id is not None:
        selected_course = db.scalar(select(Course).where(Course.id == course_id))
        if selected_course is None:
            raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    pairs_stmt = (
        select(
            Coach.id.label("coach_id"),
            Coach.branch.label("branch"),
            Coach.team.label("team"),
            Course.id.label("course_id"),
            CoachCourse.stage.label("cc_stage"),
            CoachCourse.round.label("cc_round"),
            CoachCourse.passed_at.label("cc_passed_at"),
        )
        .select_from(Coach)
        .join(Course, coach_matches_course_targets(Course.id))
        .outerjoin(
            CoachCourse,
            and_(
                CoachCourse.coach_id == Coach.id,
                CoachCourse.course_id == Course.id,
            ),
        )
        .where(coach_loginable_clause())
    )
    pairs_stmt = apply_coach_scope(
        pairs_stmt,
        admin,
        req_branch=clean_branch,
        req_team=clean_team,
    )
    if selected_course is not None:
        pairs_stmt = pairs_stmt.where(Course.id == selected_course.id)
    else:
        pairs_stmt = pairs_stmt.where(Course.published.is_(True))

    raw_rows = db.execute(pairs_stmt).all()

    pairs: list[_RequiredPair] = []
    required_pair_keys: set[tuple[int, int]] = set()
    coach_id_set: set[int] = set()
    course_id_set: set[int] = set()

    for row in raw_rows:
        cid = int(row.coach_id)
        crs_id = int(row.course_id)
        cc_stage = row.cc_stage
        cc_round = int(row.cc_round) if row.cc_round is not None else None
        passed = row.cc_passed_at is not None
        completed_round1 = cc_stage is not None and (
            passed
            or (cc_round is not None and cc_round > 1)
            or cc_stage != STAGE_LEARNING
        )
        relearning = cc_stage == STAGE_RELEARNING

        pairs.append(
            _RequiredPair(
                coach_id=cid,
                branch=str(row.branch),
                team=str(row.team) if row.team is not None else None,
                course_id=crs_id,
                completed_round1=completed_round1,
                passed=passed,
                relearning=relearning,
            )
        )
        required_pair_keys.add((cid, crs_id))
        coach_id_set.add(cid)
        course_id_set.add(crs_id)

    # Active in last 7 days: learning activity (progress heartbeat/open/completion) OR
    # non-voided exam submission on a required course in scope.
    active_coach_ids: set[int] = set()
    if coach_id_set and course_id_set:
        active_cutoff = now - timedelta(days=ACTIVE_WINDOW_DAYS)

        progress_pairs = db.execute(
            select(Progress.coach_id, Material.course_id)
            .join(Material, Material.id == Progress.material_id)
            .where(
                Progress.coach_id.in_(coach_id_set),
                Material.course_id.in_(course_id_set),
                or_(
                    Progress.last_beat_at >= active_cutoff,
                    Progress.completed_at >= active_cutoff,
                    Progress.opened_at >= active_cutoff,
                ),
            )
            .distinct()
        ).all()
        for cid, crs_id in progress_pairs:
            if (int(cid), int(crs_id)) in required_pair_keys:
                active_coach_ids.add(int(cid))

        exam_pairs = db.execute(
            select(Exam.coach_id, Exam.course_id)
            .where(
                Exam.coach_id.in_(coach_id_set),
                Exam.course_id.in_(course_id_set),
                Exam.submitted_at.is_not(None),
                Exam.voided_at.is_(None),
                Exam.submitted_at >= active_cutoff,
            )
            .distinct()
        ).all()
        for cid, crs_id in exam_pairs:
            if (int(cid), int(crs_id)) in required_pair_keys:
                active_coach_ids.add(int(cid))

    coach_count, learning_rate, pass_rate, relearning_count, active_7d = _compute_group_metrics(
        pairs, active_coach_ids
    )

    branch_groups: dict[str, list[_RequiredPair]] = defaultdict(list)
    team_groups: dict[tuple[str, str | None], list[_RequiredPair]] = defaultdict(list)
    for p in pairs:
        branch_groups[p.branch].append(p)
        team_groups[(p.branch, p.team)].append(p)

    by_branch: list[BranchDashboardRow] = []
    for br in sorted(branch_groups.keys()):
        b_cnt, b_lr, b_pr, b_rl, b_act = _compute_group_metrics(
            branch_groups[br], active_coach_ids
        )
        by_branch.append(
            BranchDashboardRow(
                branch=br,
                coach_count=b_cnt,
                learning_rate=b_lr,
                pass_rate=b_pr,
                relearning_count=b_rl,
                active_7d=b_act,
            )
        )

    by_team: list[TeamDashboardRow] = []
    for br, tm in sorted(team_groups.keys(), key=lambda key: (key[0], key[1] is None, key[1] or "")):
        t_cnt, t_lr, t_pr, t_rl, t_act = _compute_group_metrics(
            team_groups[(br, tm)], active_coach_ids
        )
        by_team.append(
            TeamDashboardRow(
                branch=br,
                team=tm,
                coach_count=t_cnt,
                learning_rate=t_lr,
                pass_rate=t_pr,
                relearning_count=t_rl,
                active_7d=t_act,
            )
        )

    return DashboardResponse(
        coach_count=coach_count,
        learning_rate=learning_rate,
        pass_rate=pass_rate,
        relearning_count=relearning_count,
        active_7d=active_7d,
        scope=format_scope_label(admin, req_branch=clean_branch, req_team=clean_team),
        course_id=int(selected_course.id) if selected_course is not None else None,
        course_name=selected_course.name if selected_course is not None else None,
        updated_at=_format_dt(now),
        by_branch=by_branch,
        by_team=by_team,
    )


def list_unqualified_coaches(
    db: Session,
    *,
    admin: AdminUser,
    settings: Settings,
    filters: UnqualifiedFilters,
    page: int,
    page_size: int,
) -> UnqualifiedListResponse:
    """List loginable required coaches who have not passed `filters.course_id` (R-08, R-09)."""
    course = db.scalar(select(Course).where(Course.id == filters.course_id))
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    count_stmt, list_stmt = build_unqualified_query(
        admin,
        filters=filters,
        phone_hmac_key=settings.phone_hmac_key,
    )

    total = int(db.scalar(count_stmt) or 0)
    offset = (page - 1) * page_size
    rows = db.execute(list_stmt.offset(offset).limit(page_size)).all()

    items = [
        UnqualifiedCoachItem(
            coach_id=int(coach.id),
            name=coach.name,
            phone_masked=mask_encrypted_phone(coach.phone_enc, settings.data_enc_key_bytes),
            branch=coach.branch,
            team=coach.team,
            stage=str(stage),
            best_pct=_decimal_to_float(best_pct),
            attempts=int(attempts or 0),
        )
        for coach, stage, best_pct, attempts in rows
    ]

    return UnqualifiedListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )
