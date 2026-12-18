"""Admin question bank management endpoints: list, detail, edit, approve, deactivate, activate.

Implements R-25, R-28, R-29, R-45, states.md §4, and api.md §5 & §7 (admin role only).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import AdminAuth, get_client_ip, get_now, require_admin
from app.errors import AppError, ErrorCode
from app.models import Course, CourseCategory, Question
from app.services.audit import write_audit
from app.services.course_rules import enforce_published_course_rules
from app.services.questions import (
    JUDGE_FIXED_OPTIONS,
    VALID_QUESTION_STATUSES,
    VALID_QUESTION_TYPES,
    lock_courses_and_questions,
    validate_question_content,
)

router = APIRouter(tags=["questions"])


class QuestionOptionInput(BaseModel):
    key: str = Field(min_length=1, max_length=4)
    text: str = Field(max_length=2000)


class QuestionUpdateRequest(BaseModel):
    type: str | None = Field(default=None, max_length=32)
    stem: str | None = Field(default=None, max_length=5000)
    options: list[QuestionOptionInput] | None = None
    answer: list[str] | None = None
    analysis: str | None = Field(default=None, max_length=5000)
    category_id: StrictInt | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=2000)


class QuestionIdsRequest(BaseModel):
    ids: list[StrictInt] = Field(min_length=1, max_length=500)


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _options_for_audit(options: list[dict[str, Any]]) -> dict[str, str]:
    """Serialize options as {A: text, ...} so audit sanitizer does not strip 'key'."""
    return {str(opt["key"]): str(opt["text"]) for opt in options}


def _serialize_question(
    question: Question,
    *,
    course_name: str | None = None,
    category_name: str | None = None,
) -> dict[str, Any]:
    return {
        "id": question.id,
        "course_id": question.course_id,
        "course_name": course_name,
        "category_id": question.category_id,
        "category_name": category_name,
        "version": question.version,
        "type": question.type,
        "stem": question.stem,
        "options": question.options,
        "answer": list(question.answer),
        "analysis": question.analysis,
        "status": question.status,
        "source_ref": question.source_ref,
        "note": question.note,
        "reviewed_by": question.reviewed_by,
        "reviewed_at": _format_dt(question.reviewed_at),
        "created_at": _format_dt(question.created_at),
        "updated_at": _format_dt(question.updated_at),
    }


def _validate_target_ids(raw_ids: list[int]) -> list[int]:
    if any(qid < 1 for qid in raw_ids):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "题目 ID 必须为正整数",
            details={"fields": [{"field": "ids", "reason": "题目 ID 必须为正整数"}]},
        )
    return list(dict.fromkeys(raw_ids))


@router.get("/api/admin/questions")
def list_questions(
    course_id: int | None = Query(default=None, ge=1),
    category_id: int | None = Query(default=None, ge=1),
    type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List questions with optional course, category, type, status, and keyword filters."""
    conditions = []

    if course_id is not None:
        conditions.append(Question.course_id == course_id)

    if category_id is not None:
        conditions.append(Question.category_id == category_id)

    if type is not None and type.strip():
        clean_type = type.strip()
        if clean_type not in VALID_QUESTION_TYPES:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "题型筛选值无效",
                details={
                    "fields": [
                        {"field": "type", "reason": "题型必须为 single、multiple 或 judge"}
                    ]
                },
            )
        conditions.append(Question.type == clean_type)

    if status is not None and status.strip():
        clean_status = status.strip()
        if clean_status not in VALID_QUESTION_STATUSES:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "状态筛选值无效",
                details={
                    "fields": [
                        {
                            "field": "status",
                            "reason": "状态必须为 pending_review、active 或 inactive",
                        }
                    ]
                },
            )
        conditions.append(Question.status == clean_status)

    if q is not None and q.strip():
        pattern = f"%{_escape_like(q.strip())}%"
        conditions.append(
            or_(
                Question.stem.ilike(pattern, escape="\\"),
                Question.source_ref.ilike(pattern, escape="\\"),
                Question.note.ilike(pattern, escape="\\"),
            )
        )

    total_stmt = select(func.count(Question.id))
    if conditions:
        total_stmt = total_stmt.where(*conditions)
    total = int(db.scalar(total_stmt) or 0)

    offset = (page - 1) * page_size
    rows_stmt = (
        select(Question, Course.name, CourseCategory.name)
        .join(Course, Course.id == Question.course_id)
        .join(CourseCategory, CourseCategory.id == Question.category_id)
    )
    if conditions:
        rows_stmt = rows_stmt.where(*conditions)
    rows_stmt = rows_stmt.order_by(Question.id.asc()).offset(offset).limit(page_size)
    rows = db.execute(rows_stmt).all()

    return {
        "items": [
            _serialize_question(question, course_name=cname, category_name=cat_name)
            for question, cname, cat_name in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/api/admin/questions/approve")
def approve_questions(
    payload: QuestionIdsRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, int]:
    """Approve pending_review questions (R-28: multiple-choice MUST be approved one by one)."""
    target_ids = _validate_target_ids(payload.ids)
    courses_by_id, questions_by_id = lock_courses_and_questions(db, target_ids)
    ordered_questions = [questions_by_id[qid] for qid in target_ids]

    # R-28: Reject the entire batch if len > 1 and any question is multiple-choice
    if len(target_ids) > 1 and any(q.type == "multiple" for q in ordered_questions):
        db.rollback()
        raise AppError(
            ErrorCode.REVIEW_ONE_BY_ONE,
            "多选题只能逐题审核通过，批量通过不能包含多选题",
        )

    # states.md §4: only pending_review -> active is allowed on approve
    invalid_ids = [q.id for q in ordered_questions if q.status != "pending_review"]
    if invalid_ids:
        db.rollback()
        raise AppError(
            ErrorCode.INVALID_STATE,
            "只有待审核状态的题目可以通过审核",
            details={"invalid_ids": invalid_ids},
        )

    affected_published_course_ids: set[int] = set()
    for q in ordered_questions:
        q.status = "active"
        q.reviewed_by = auth.admin.id
        q.reviewed_at = now
        q.updated_at = now
        course = courses_by_id.get(q.course_id)
        if course is not None and course.published:
            affected_published_course_ids.add(course.id)

    db.flush()

    # R-45: approving a question into a category without published material on a published course
    for cid in sorted(affected_published_course_ids):
        enforce_published_course_rules(
            db,
            cid,
            message="通过审核会破坏已发布课程的发布条件（如所选类别尚无已发布资料）",
        )

    course_names = sorted({courses_by_id[q.course_id].name for q in ordered_questions})
    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="question.approve",
        target_type="question",
        target_id=target_ids[0] if len(target_ids) == 1 else ",".join(str(i) for i in target_ids),
        detail={
            "ids": target_ids,
            "approved": len(ordered_questions),
            "course_names": course_names,
            "items": [
                {
                    "id": q.id,
                    "course_name": courses_by_id[q.course_id].name,
                    "type": q.type,
                    "source_ref": q.source_ref,
                    "version": q.version,
                }
                for q in ordered_questions
            ],
        },
        ip=client_ip,
        at=now,
    )
    db.commit()

    return {"approved": len(ordered_questions)}


@router.post("/api/admin/questions/deactivate")
def deactivate_questions(
    payload: QuestionIdsRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, int]:
    """Deactivate active questions (active -> inactive), rolling back entire batch if R-45 violated."""
    target_ids = _validate_target_ids(payload.ids)
    courses_by_id, questions_by_id = lock_courses_and_questions(db, target_ids)
    ordered_questions = [questions_by_id[qid] for qid in target_ids]

    # states.md §4: only active -> inactive
    invalid_ids = [q.id for q in ordered_questions if q.status != "active"]
    if invalid_ids:
        db.rollback()
        raise AppError(
            ErrorCode.INVALID_STATE,
            "只有已启用状态的题目可以停用",
            details={"invalid_ids": invalid_ids},
        )

    affected_published_course_ids: set[int] = set()
    for q in ordered_questions:
        q.status = "inactive"
        q.updated_at = now
        course = courses_by_id.get(q.course_id)
        if course is not None and course.published:
            affected_published_course_ids.add(course.id)

    db.flush()

    # R-45: check every affected published course; rollback ENTIRE batch if violated
    for cid in sorted(affected_published_course_ids):
        enforce_published_course_rules(
            db,
            cid,
            message="停用题目会导致已发布课程不满足发布条件，操作已全部取消",
        )

    course_names = sorted({courses_by_id[q.course_id].name for q in ordered_questions})
    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="question.deactivate",
        target_type="question",
        target_id=target_ids[0] if len(target_ids) == 1 else ",".join(str(i) for i in target_ids),
        detail={
            "ids": target_ids,
            "changed": len(ordered_questions),
            "course_names": course_names,
            "items": [
                {
                    "id": q.id,
                    "course_name": courses_by_id[q.course_id].name,
                    "type": q.type,
                    "source_ref": q.source_ref,
                }
                for q in ordered_questions
            ],
        },
        ip=client_ip,
        at=now,
    )
    db.commit()

    return {"changed": len(ordered_questions)}


@router.post("/api/admin/questions/activate")
def activate_questions(
    payload: QuestionIdsRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, int]:
    """Re-activate previously reviewed inactive questions (inactive -> active, states.md §4)."""
    target_ids = _validate_target_ids(payload.ids)
    courses_by_id, questions_by_id = lock_courses_and_questions(db, target_ids)
    ordered_questions = [questions_by_id[qid] for qid in target_ids]

    # states.md §4 & active_reviewed_ck: only reviewed inactive -> active
    invalid_ids = [
        q.id
        for q in ordered_questions
        if q.status != "inactive" or q.reviewed_by is None or q.reviewed_at is None
    ]
    if invalid_ids:
        db.rollback()
        raise AppError(
            ErrorCode.INVALID_STATE,
            "只有已停用且已审核的题目可以重新启用",
            details={"invalid_ids": invalid_ids},
        )

    affected_published_course_ids: set[int] = set()
    for q in ordered_questions:
        q.status = "active"
        q.updated_at = now
        course = courses_by_id.get(q.course_id)
        if course is not None and course.published:
            affected_published_course_ids.add(course.id)

    db.flush()

    # R-45: ensure category still has published material on published courses
    for cid in sorted(affected_published_course_ids):
        enforce_published_course_rules(
            db,
            cid,
            message="重新启用题目会破坏已发布课程的发布条件（如所选类别尚无已发布资料）",
        )

    course_names = sorted({courses_by_id[q.course_id].name for q in ordered_questions})
    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="question.activate",
        target_type="question",
        target_id=target_ids[0] if len(target_ids) == 1 else ",".join(str(i) for i in target_ids),
        detail={
            "ids": target_ids,
            "changed": len(ordered_questions),
            "course_names": course_names,
            "items": [
                {
                    "id": q.id,
                    "course_name": courses_by_id[q.course_id].name,
                    "type": q.type,
                    "source_ref": q.source_ref,
                }
                for q in ordered_questions
            ],
        },
        ip=client_ip,
        at=now,
    )
    db.commit()

    return {"changed": len(ordered_questions)}


@router.get("/api/admin/questions/{question_id}")
def get_question(
    question_id: int,
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Fetch a single question by ID with course and category names."""
    row = db.execute(
        select(Question, Course.name, CourseCategory.name)
        .join(Course, Course.id == Question.course_id)
        .join(CourseCategory, CourseCategory.id == Question.category_id)
        .where(Question.id == question_id)
    ).first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "题目不存在")
    question, course_name, category_name = row
    return _serialize_question(
        question, course_name=course_name, category_name=category_name
    )


@router.patch("/api/admin/questions/{question_id}")
def update_question(
    question_id: int,
    payload: QuestionUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Update a question's content/category/metadata with R-25, R-29, and R-45 enforcement."""
    courses_by_id, questions_by_id = lock_courses_and_questions(db, [question_id])
    question = questions_by_id[question_id]
    course = courses_by_id[question.course_id]

    fields_set = payload.model_fields_set

    # Reject explicit null on required fields
    for req_field in ("type", "stem", "options", "answer", "category_id"):
        if req_field in fields_set and getattr(payload, req_field) is None:
            db.rollback()
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"字段 {req_field} 不能为空",
                details={"fields": [{"field": req_field, "reason": "不能为空"}]},
            )

    old_type = question.type
    old_stem = question.stem
    old_options = list(question.options)
    old_answer = list(question.answer)
    old_analysis = question.analysis
    old_category_id = question.category_id
    old_note = question.note
    old_version = question.version
    old_status = question.status

    new_type = payload.type.strip() if ("type" in fields_set and payload.type is not None) else old_type
    new_stem = payload.stem if ("stem" in fields_set and payload.stem is not None) else old_stem

    if "options" in fields_set and payload.options is not None:
        raw_options: list[dict[str, Any]] = [
            {"key": o.key, "text": o.text} for o in payload.options
        ]
    elif new_type == "judge" and old_type != "judge":
        raw_options = [dict(o) for o in JUDGE_FIXED_OPTIONS]
    else:
        raw_options = old_options

    raw_answer = payload.answer if ("answer" in fields_set and payload.answer is not None) else old_answer

    try:
        new_type, new_stem, new_options, new_answer = validate_question_content(
            q_type=new_type,
            stem=new_stem,
            options=raw_options,
            answer=raw_answer,
        )
    except AppError:
        db.rollback()
        raise

    new_category_id = old_category_id
    if "category_id" in fields_set and payload.category_id is not None:
        if payload.category_id != old_category_id:
            target_cat = db.scalar(
                select(CourseCategory).where(
                    CourseCategory.id == payload.category_id,
                    CourseCategory.course_id == question.course_id,
                )
            )
            if target_cat is None or not target_cat.active:
                db.rollback()
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "类别不存在、不属于该课程或已停用",
                    details={
                        "fields": [
                            {
                                "field": "category_id",
                                "reason": "类别不存在、不属于该课程或已停用",
                            }
                        ]
                    },
                )
            new_category_id = target_cat.id

    new_analysis = (
        _clean_optional_text(payload.analysis)
        if "analysis" in fields_set
        else old_analysis
    )
    new_note = (
        _clean_optional_text(payload.note)
        if "note" in fields_set
        else old_note
    )

    content_changed = (
        new_type != old_type
        or new_stem != old_stem
        or new_options != old_options
        or new_answer != old_answer
    )

    changes: dict[str, dict[str, Any]] = {}
    if new_type != old_type:
        changes["type"] = {"before": old_type, "after": new_type}
    if new_stem != old_stem:
        changes["stem"] = {"before": old_stem, "after": new_stem}
    if new_options != old_options:
        changes["options"] = {
            "before": _options_for_audit(old_options),
            "after": _options_for_audit(new_options),
        }
    if new_answer != old_answer:
        changes["answer"] = {"before": old_answer, "after": new_answer}
    if new_analysis != old_analysis:
        changes["analysis"] = {"before": old_analysis, "after": new_analysis}
    if new_category_id != old_category_id:
        changes["category_id"] = {"before": old_category_id, "after": new_category_id}
    if new_note != old_note:
        changes["note"] = {"before": old_note, "after": new_note}

    question.type = new_type
    question.stem = new_stem
    question.options = new_options
    question.answer = new_answer
    question.analysis = new_analysis
    question.category_id = new_category_id
    question.note = new_note

    # R-29 & states.md §4: editing stem/options/answer/type on active/inactive -> v+1 & pending_review
    if content_changed and old_status in ("active", "inactive"):
        question.version = old_version + 1
        question.status = "pending_review"
        question.reviewed_by = None
        question.reviewed_at = None
        changes["version"] = {"before": old_version, "after": question.version}
        changes["status"] = {"before": old_status, "after": question.status}

    if changes:
        question.updated_at = now
        db.flush()

        # R-45: enforce published course rules if active status or category was impacted
        if course.published and (old_status == "active" or question.status == "active"):
            enforce_published_course_rules(
                db,
                course.id,
                message="修改题目会破坏已发布课程的发布条件",
            )

        write_audit(
            db,
            actor_type="admin",
            actor_id=auth.admin.id,
            action="question.update",
            target_type="question",
            target_id=question.id,
            detail={
                "course_id": course.id,
                "course_name": course.name,
                "source_ref": question.source_ref,
                "changes": changes,
            },
            ip=client_ip,
            at=now,
        )
        db.commit()
        db.refresh(question)
    else:
        db.commit()

    category_name = db.scalar(
        select(CourseCategory.name).where(CourseCategory.id == question.category_id)
    )
    return _serialize_question(
        question, course_name=course.name, category_name=category_name
    )
