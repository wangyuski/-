"""Admin endpoints for courses, publish/unpublish, required targets, and categories.

Implements R-12, R-13, R-31, R-40, R-45, D-02, D-05, and api.md §5 & §7 (admin role only).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field, StrictBool, StrictInt
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import AdminAuth, get_client_ip, get_now, require_admin
from app.errors import AppError, ErrorCode
from app.models import (
    Course,
    CourseCategory,
    CourseTarget,
    ExamItem,
    Material,
    Question,
    Upload,
)
from app.services.audit import write_audit
from app.services.course_rules import (
    VALID_RELEARN_MODES,
    VALID_REVEAL_POLICIES,
    VALID_TARGET_BOARDS,
    count_active_questions,
    count_matched_coaches,
    course_warnings,
    create_preset_categories,
    effective_pass_pct,
    enforce_published_course_rules,
    get_or_create_app_settings,
    lock_course,
    publish_blockers,
)

router = APIRouter(tags=["courses_admin"])


class CourseCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    sort: StrictInt = 0


class CourseUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    sort: StrictInt | None = None
    pass_pct: StrictInt | None = Field(default=None, ge=1, le=100)
    draw_count: StrictInt | None = Field(default=None, ge=1)
    duration_min: StrictInt | None = Field(default=None, ge=1, le=300)
    relearn_mode: str | None = None
    reveal_policy: str | None = None


class TargetItem(BaseModel):
    branch: str | None = Field(default=None, max_length=100)
    team: str | None = Field(default=None, max_length=100)
    board: str | None = Field(default=None, max_length=32)


class CourseTargetsUpdateRequest(BaseModel):
    targets: list[TargetItem]


class CategoryCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    sort: StrictInt = 0


class CategoryUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    sort: StrictInt | None = None
    active: StrictBool | None = None


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _is_unique_violation(exc: IntegrityError, needle: str = "") -> bool:
    orig = exc.orig
    if orig is None:
        return False
    pgcode = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if pgcode == "23505":
        return True
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) or ""
    if needle and needle in constraint_name:
        return True
    return needle in str(orig) if needle else False


def _is_fk_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    pgcode = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    return pgcode == "23503"


def _serialize_target(target: CourseTarget) -> dict[str, Any]:
    return {
        "id": target.id,
        "branch": target.branch,
        "team": target.team,
        "board": target.board,
    }


def _load_course_targets(db: Session, course_id: int) -> list[CourseTarget]:
    return list(
        db.scalars(
            select(CourseTarget)
            .where(CourseTarget.course_id == course_id)
            .order_by(CourseTarget.id.asc())
        ).all()
    )


def _serialize_course(db: Session, course: Course) -> dict[str, Any]:
    setting = get_or_create_app_settings(db)
    active_q_count = count_active_questions(db, course.id)
    eff_pass = effective_pass_pct(course, setting.default_pass_pct)
    blockers = publish_blockers(db, course.id)
    warnings = course_warnings(course.draw_count, active_q_count)
    targets = _load_course_targets(db, course.id)
    matched_count = count_matched_coaches(db, course.id)

    return {
        "id": course.id,
        "name": course.name,
        "sort": course.sort,
        "pass_pct": course.pass_pct,
        "draw_count": course.draw_count,
        "duration_min": course.duration_min,
        "relearn_mode": course.relearn_mode,
        "reveal_policy": course.reveal_policy,
        "published": course.published,
        "published_at": _format_dt(course.published_at),
        "created_at": _format_dt(course.created_at),
        "updated_at": _format_dt(course.updated_at),
        "active_question_count": active_q_count,
        "effective_pass_pct": eff_pass,
        "publish_blockers": blockers,
        "warnings": warnings,
        "targets": [_serialize_target(t) for t in targets],
        "matched_coach_count": matched_count,
    }


def _category_counts(db: Session, category_id: int) -> tuple[int, int]:
    mat_count = int(
        db.scalar(select(func.count(Material.id)).where(Material.category_id == category_id)) or 0
    )
    q_count = int(
        db.scalar(select(func.count(Question.id)).where(Question.category_id == category_id)) or 0
    )
    return mat_count, q_count


def _serialize_category(
    category: CourseCategory,
    *,
    material_count: int,
    question_count: int,
) -> dict[str, Any]:
    return {
        "id": category.id,
        "course_id": category.course_id,
        "name": category.name,
        "sort": category.sort,
        "active": category.active,
        "material_count": material_count,
        "question_count": question_count,
        "created_at": _format_dt(category.created_at),
    }


# ==================== Courses ====================


@router.get("/api/admin/courses")
def list_courses(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    total = int(db.scalar(select(func.count(Course.id))) or 0)
    offset = (page - 1) * page_size
    courses = db.scalars(
        select(Course)
        .order_by(Course.sort.asc(), Course.id.asc())
        .offset(offset)
        .limit(page_size)
    ).all()
    return {
        "items": [_serialize_course(db, c) for c in courses],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/api/admin/courses", status_code=status.HTTP_201_CREATED)
def create_course(
    payload: CourseCreateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    clean_name = payload.name.strip()
    if not clean_name:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "课程名称不能为空",
            details={"fields": [{"field": "name", "reason": "课程名称不能为空"}]},
        )

    existing = db.scalar(select(Course.id).where(Course.name == clean_name))
    if existing is not None:
        raise AppError(ErrorCode.DUPLICATE, "课程名称已存在")

    # D-02 & D-05: Never set default pass_pct, draw_count, duration_min, or course_targets
    course = Course(
        name=clean_name,
        sort=payload.sort,
        pass_pct=None,
        draw_count=None,
        duration_min=None,
        relearn_mode="linked",
        reveal_policy="after_pass",
        published=False,
        published_at=None,
        created_at=now,
        updated_at=now,
    )
    db.add(course)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_unique_violation(exc, "courses_name_key"):
            raise AppError(ErrorCode.DUPLICATE, "课程名称已存在") from exc
        raise

    # R-13: Auto-create 3 preset categories (教学理论, 滑行技术, 安全规范)
    create_preset_categories(db, course.id, now=now)

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="course.create",
        target_type="course",
        target_id=course.id,
        detail={
            "name": course.name,
            "sort": course.sort,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(course)
    return _serialize_course(db, course)


@router.get("/api/admin/courses/{course_id}")
def get_course(
    course_id: int,
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    course = db.scalar(select(Course).where(Course.id == course_id))
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")
    return _serialize_course(db, course)


@router.patch("/api/admin/courses/{course_id}")
def update_course(
    course_id: int,
    payload: CourseUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    course = lock_course(db, course_id, lock_settings=True)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    fields_set = payload.model_fields_set
    field_errors: list[dict[str, str]] = []

    new_name = course.name
    if "name" in fields_set:
        if payload.name is None or not payload.name.strip():
            field_errors.append({"field": "name", "reason": "课程名称不能为空"})
        else:
            new_name = payload.name.strip()

    new_sort = course.sort
    if "sort" in fields_set:
        if payload.sort is None:
            field_errors.append({"field": "sort", "reason": "排序值必须为整数"})
        else:
            new_sort = payload.sort

    new_pass_pct = course.pass_pct
    if "pass_pct" in fields_set:
        new_pass_pct = payload.pass_pct

    new_draw_count = course.draw_count
    if "draw_count" in fields_set:
        new_draw_count = payload.draw_count

    new_duration_min = course.duration_min
    if "duration_min" in fields_set:
        new_duration_min = payload.duration_min

    new_relearn_mode = course.relearn_mode
    if "relearn_mode" in fields_set:
        if payload.relearn_mode is None or payload.relearn_mode not in VALID_RELEARN_MODES:
            field_errors.append(
                {"field": "relearn_mode", "reason": "重学模式必须为 linked 或 full"}
            )
        else:
            new_relearn_mode = payload.relearn_mode

    new_reveal_policy = course.reveal_policy
    if "reveal_policy" in fields_set:
        if payload.reveal_policy is None or payload.reveal_policy not in VALID_REVEAL_POLICIES:
            field_errors.append(
                {"field": "reveal_policy", "reason": "答案公布策略必须为 after_pass 或 on_fail"}
            )
        else:
            new_reveal_policy = payload.reveal_policy

    if field_errors:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            field_errors[0]["reason"],
            details={"fields": field_errors},
        )

    if new_name != course.name:
        dup = db.scalar(
            select(Course.id).where(Course.name == new_name, Course.id != course.id)
        )
        if dup is not None:
            raise AppError(ErrorCode.DUPLICATE, "课程名称已存在")

    # R-31: draw_count cannot exceed active question count
    if "draw_count" in fields_set and new_draw_count is not None:
        active_q_count = count_active_questions(db, course.id)
        if new_draw_count > active_q_count:
            raise AppError(
                ErrorCode.DRAW_COUNT_EXCEEDED,
                f"抽题数不能超过启用题数（当前启用 {active_q_count} 题）",
                details={"max": active_q_count},
            )

    changes: dict[str, dict[str, Any]] = {}

    def _apply(field: str, new_val: Any) -> None:
        old_val = getattr(course, field)
        if old_val != new_val:
            changes[field] = {"before": old_val, "after": new_val}
            setattr(course, field, new_val)

    _apply("name", new_name)
    _apply("sort", new_sort)
    _apply("pass_pct", new_pass_pct)
    _apply("draw_count", new_draw_count)
    _apply("duration_min", new_duration_min)
    _apply("relearn_mode", new_relearn_mode)
    _apply("reveal_policy", new_reveal_policy)

    if changes:
        course.updated_at = now

    # R-45: Validate already-published course inside the same transaction
    enforce_published_course_rules(db, course.id)

    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_unique_violation(exc, "courses_name_key"):
            raise AppError(ErrorCode.DUPLICATE, "课程名称已存在") from exc
        raise

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="course.update",
        target_type="course",
        target_id=course.id,
        detail={
            "name": course.name,
            "changes": changes,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(course)
    return _serialize_course(db, course)


@router.post("/api/admin/courses/{course_id}/publish")
def publish_course(
    course_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    course = lock_course(db, course_id, lock_settings=True)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    blockers = publish_blockers(db, course.id)
    if blockers:
        db.rollback()
        raise AppError(
            ErrorCode.COURSE_RULE_VIOLATED,
            "课程尚未满足发布条件",
            details={"reasons": blockers},
        )

    before_published = course.published
    changes: dict[str, dict[str, Any]] = {}
    if not course.published:
        course.published = True
        course.published_at = now
        course.updated_at = now
        changes["published"] = {"before": before_published, "after": True}

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="course.publish",
        target_type="course",
        target_id=course.id,
        detail={
            "name": course.name,
            "changes": changes,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(course)
    return _serialize_course(db, course)


@router.post("/api/admin/courses/{course_id}/unpublish")
def unpublish_course(
    course_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    course = lock_course(db, course_id, lock_settings=True)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    before_published = course.published
    changes: dict[str, dict[str, Any]] = {}
    if course.published:
        course.published = False
        course.updated_at = now
        changes["published"] = {"before": before_published, "after": False}

    # api.md §5: unpublishing does NOT affect exams already in progress
    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="course.unpublish",
        target_type="course",
        target_id=course.id,
        detail={
            "name": course.name,
            "changes": changes,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(course)
    return _serialize_course(db, course)


# ==================== Targets ====================


@router.get("/api/admin/courses/{course_id}/targets")
def get_course_targets(
    course_id: int,
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    course = db.scalar(select(Course).where(Course.id == course_id))
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")
    targets = _load_course_targets(db, course.id)
    return {
        "targets": [_serialize_target(t) for t in targets],
        "matched_coach_count": count_matched_coaches(db, course.id),
    }


@router.put("/api/admin/courses/{course_id}/targets")
def replace_course_targets(
    course_id: int,
    payload: CourseTargetsUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    # Validate and normalize target rows
    normalized_rows: list[tuple[str | None, str | None, str | None]] = []
    seen: set[tuple[str | None, str | None, str | None]] = set()
    field_errors: list[dict[str, str]] = []

    for idx, item in enumerate(payload.targets):
        branch = _clean_optional_str(item.branch)
        team = _clean_optional_str(item.team)
        board = _clean_optional_str(item.board)

        if team is not None and branch is None:
            field_errors.append(
                {
                    "field": f"targets.{idx}.team",
                    "reason": "指定队伍时必须同时指定分校",
                }
            )
        if board is not None and board not in VALID_TARGET_BOARDS:
            field_errors.append(
                {
                    "field": f"targets.{idx}.board",
                    "reason": "板型必须为 snowboard、ski 或留空",
                }
            )

        key = (branch, team, board)
        if key not in seen:
            seen.add(key)
            normalized_rows.append(key)

    if field_errors:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            field_errors[0]["reason"],
            details={"fields": field_errors},
        )

    course = lock_course(db, course_id, lock_settings=True)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    existing_targets = _load_course_targets(db, course.id)
    before_targets = [
        {"branch": t.branch, "team": t.team, "board": t.board} for t in existing_targets
    ]

    db.execute(delete(CourseTarget).where(CourseTarget.course_id == course.id))
    db.flush()

    new_target_objs: list[CourseTarget] = []
    for branch, team, board in normalized_rows:
        row = CourseTarget(
            course_id=course.id,
            branch=branch,
            team=team,
            board=board,
        )
        db.add(row)
        new_target_objs.append(row)
    db.flush()

    # R-45: Replacing targets on a published course with empty list must roll back & reject
    enforce_published_course_rules(db, course.id)

    after_targets = [
        {"branch": t.branch, "team": t.team, "board": t.board} for t in new_target_objs
    ]
    matched_count = count_matched_coaches(db, course.id)
    course.updated_at = now

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="course.targets_update",
        target_type="course",
        target_id=course.id,
        detail={
            "name": course.name,
            "changes": {"targets": {"before": before_targets, "after": after_targets}},
            "matched_coach_count": matched_count,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()

    refreshed = _load_course_targets(db, course.id)
    return {
        "targets": [_serialize_target(t) for t in refreshed],
        "matched_coach_count": matched_count,
    }


# ==================== Categories ====================


@router.get("/api/admin/courses/{course_id}/categories")
def list_course_categories(
    course_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=100),
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    course_exists = db.scalar(select(Course.id).where(Course.id == course_id))
    if course_exists is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    total = int(
        db.scalar(
            select(func.count(CourseCategory.id)).where(CourseCategory.course_id == course_id)
        )
        or 0
    )
    offset = (page - 1) * page_size
    categories = db.scalars(
        select(CourseCategory)
        .where(CourseCategory.course_id == course_id)
        .order_by(CourseCategory.sort.asc(), CourseCategory.id.asc())
        .offset(offset)
        .limit(page_size)
    ).all()

    cat_ids = [c.id for c in categories]
    mat_counts: dict[int, int] = {}
    q_counts: dict[int, int] = {}
    if cat_ids:
        for cid, cnt in db.execute(
            select(Material.category_id, func.count(Material.id))
            .where(Material.category_id.in_(cat_ids))
            .group_by(Material.category_id)
        ).all():
            mat_counts[int(cid)] = int(cnt)
        for cid, cnt in db.execute(
            select(Question.category_id, func.count(Question.id))
            .where(Question.category_id.in_(cat_ids))
            .group_by(Question.category_id)
        ).all():
            q_counts[int(cid)] = int(cnt)

    return {
        "items": [
            _serialize_category(
                c,
                material_count=mat_counts.get(c.id, 0),
                question_count=q_counts.get(c.id, 0),
            )
            for c in categories
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/api/admin/courses/{course_id}/categories", status_code=status.HTTP_201_CREATED)
def create_course_category(
    course_id: int,
    payload: CategoryCreateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    clean_name = payload.name.strip()
    if not clean_name:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "类别名称不能为空",
            details={"fields": [{"field": "name", "reason": "类别名称不能为空"}]},
        )

    course = lock_course(db, course_id, lock_settings=False)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    existing = db.scalar(
        select(CourseCategory.id).where(
            CourseCategory.course_id == course.id,
            CourseCategory.name == clean_name,
        )
    )
    if existing is not None:
        raise AppError(ErrorCode.DUPLICATE, "该课程下已存在同名类别")

    category = CourseCategory(
        course_id=course.id,
        name=clean_name,
        sort=payload.sort,
        active=True,
        created_at=now,
    )
    db.add(category)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_unique_violation(exc):
            raise AppError(ErrorCode.DUPLICATE, "该课程下已存在同名类别") from exc
        raise

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="category.create",
        target_type="course_category",
        target_id=category.id,
        detail={
            "course_id": course.id,
            "course_name": course.name,
            "name": category.name,
            "sort": category.sort,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(category)
    return _serialize_category(category, material_count=0, question_count=0)


@router.patch("/api/admin/categories/{category_id}")
def update_course_category(
    category_id: int,
    payload: CategoryUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    course_id = db.scalar(
        select(CourseCategory.course_id).where(CourseCategory.id == category_id)
    )
    if course_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "类别不存在")

    course = lock_course(db, course_id, lock_settings=False)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    category = db.scalar(
        select(CourseCategory)
        .where(CourseCategory.id == category_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if category is None:
        raise AppError(ErrorCode.NOT_FOUND, "类别不存在")

    fields_set = payload.model_fields_set
    field_errors: list[dict[str, str]] = []

    new_name = category.name
    if "name" in fields_set:
        if payload.name is None or not payload.name.strip():
            field_errors.append({"field": "name", "reason": "类别名称不能为空"})
        else:
            new_name = payload.name.strip()

    new_sort = category.sort
    if "sort" in fields_set:
        if payload.sort is None:
            field_errors.append({"field": "sort", "reason": "排序值必须为整数"})
        else:
            new_sort = payload.sort

    new_active = category.active
    if "active" in fields_set:
        if payload.active is None:
            field_errors.append({"field": "active", "reason": "active 必须为布尔值"})
        else:
            new_active = payload.active

    if field_errors:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            field_errors[0]["reason"],
            details={"fields": field_errors},
        )

    if new_name != category.name:
        dup = db.scalar(
            select(CourseCategory.id).where(
                CourseCategory.course_id == category.course_id,
                CourseCategory.name == new_name,
                CourseCategory.id != category.id,
            )
        )
        if dup is not None:
            raise AppError(ErrorCode.DUPLICATE, "该课程下已存在同名类别")

    changes: dict[str, dict[str, Any]] = {}
    if new_name != category.name:
        changes["name"] = {"before": category.name, "after": new_name}
        category.name = new_name
    if new_sort != category.sort:
        changes["sort"] = {"before": category.sort, "after": new_sort}
        category.sort = new_sort
    if new_active != category.active:
        changes["active"] = {"before": category.active, "after": new_active}
        category.active = new_active

    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_unique_violation(exc):
            raise AppError(ErrorCode.DUPLICATE, "该课程下已存在同名类别") from exc
        raise

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="category.update",
        target_type="course_category",
        target_id=category.id,
        detail={
            "course_id": course.id,
            "course_name": course.name,
            "name": category.name,
            "changes": changes,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(category)
    mat_count, q_count = _category_counts(db, category.id)
    return _serialize_category(category, material_count=mat_count, question_count=q_count)


@router.delete("/api/admin/categories/{category_id}")
def delete_course_category(
    category_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    course_id = db.scalar(
        select(CourseCategory.course_id).where(CourseCategory.id == category_id)
    )
    if course_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "类别不存在")

    course = lock_course(db, course_id, lock_settings=False)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    category = db.scalar(
        select(CourseCategory)
        .where(CourseCategory.id == category_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if category is None:
        raise AppError(ErrorCode.NOT_FOUND, "类别不存在")

    # R-13: Referenced categories cannot be deleted (check materials, questions, uploads, exam_items)
    has_material = db.scalar(
        select(Material.id).where(Material.category_id == category.id).limit(1)
    )
    has_question = db.scalar(
        select(Question.id).where(Question.category_id == category.id).limit(1)
    )
    has_upload = db.scalar(
        select(Upload.id).where(Upload.category_id == category.id).limit(1)
    )
    has_exam_item = db.scalar(
        select(ExamItem.exam_id).where(ExamItem.category_id == category.id).limit(1)
    )
    if (
        has_material is not None
        or has_question is not None
        or has_upload is not None
        or has_exam_item is not None
    ):
        db.rollback()
        raise AppError(ErrorCode.IN_USE, "类别已被引用，无法删除")

    deleted_snapshot = _serialize_category(category, material_count=0, question_count=0)
    cat_name = category.name
    cat_id = category.id

    db.delete(category)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_fk_violation(exc):
            raise AppError(ErrorCode.IN_USE, "类别已被引用，无法删除") from exc
        raise

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="category.delete",
        target_type="course_category",
        target_id=cat_id,
        detail={
            "course_id": course.id,
            "course_name": course.name,
            "name": cat_name,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    return deleted_snapshot
