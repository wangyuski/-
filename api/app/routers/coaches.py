"""Admin coach roster list, detail, and single-coach update endpoints (R-03, R-07..R-09, api.md §6-7)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import (
    AdminAuth,
    get_app_settings,
    get_client_ip,
    get_now,
    require_admin,
    require_any_admin,
)
from app.errors import AppError, ErrorCode
from app.models import Coach
from app.services.audit import write_audit
from app.services.crypto import (
    compute_phone_hmac,
    encrypt_phone,
    mask_encrypted_phone,
    mask_phone,
)
from app.services.export import build_xlsx_response
from app.services.pins import export_initial_pins, reset_coach_pin
from app.services.roster import (
    VALID_COACH_BOARDS,
    VALID_COACH_STATUSES,
    VALID_LOGIN_STATES,
    compute_coach_login_state,
    is_valid_phone,
    revoke_coach_sessions,
)
from app.services.scope import apply_coach_scope, coach_in_scope

router = APIRouter(tags=["coaches"])

_BOARD_FILTER_VALUES = frozenset({"snowboard", "ski", "both", "unknown"})
_BOARD_CANONICAL_LABELS: dict[str, str] = {
    "snowboard": "单板",
    "ski": "双板",
    "both": "双修",
}


class CoachUpdateRequest(BaseModel):
    phone: str | None = Field(default=None, max_length=32)
    status: str | None = Field(default=None, max_length=32)
    board: str | None = Field(default=None, max_length=32)
    team: str | None = Field(default=None, max_length=100)
    branch: str | None = Field(default=None, max_length=100)
    name: str | None = Field(default=None, max_length=100)
    staff_no: str | None = Field(default=None, max_length=100)
    grade: str | None = Field(default=None, max_length=100)
    duty: str | None = Field(default=None, max_length=100)


class InitialPinsExportRequest(BaseModel):
    branch: str | None = Field(default=None, max_length=100)
    team: str | None = Field(default=None, max_length=100)


def _format_dt(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _is_phone_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) or ""
    if "phone_hmac" in constraint_name:
        return True
    return "coaches_phone_hmac_key" in str(orig)


def serialize_coach(coach: Coach, *, data_enc_key_bytes: bytes) -> dict[str, Any]:
    """Serialize a Coach for admin API responses with R-09 masked phone only."""
    return {
        "id": coach.id,
        "staff_no": coach.staff_no,
        "name": coach.name,
        "phone_masked": mask_encrypted_phone(coach.phone_enc, data_enc_key_bytes),
        "branch": coach.branch,
        "team": coach.team,
        "board_raw": coach.board_raw,
        "board": coach.board,
        "grade": coach.grade,
        "duty": coach.duty,
        "status": coach.status,
        "login_state": compute_coach_login_state(coach),
        "pin_must_change": coach.pin_must_change,
        "created_at": _format_dt(coach.created_at),
        "updated_at": _format_dt(coach.updated_at),
    }


@router.get("/api/admin/coaches")
def list_coaches(
    branch: str | None = Query(default=None),
    team: str | None = Query(default=None),
    board: str | None = Query(default=None),
    status: str | None = Query(default=None),
    login_state: str | None = Query(default=None),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """List coaches strictly scoped to the caller's role/branch/team (R-08, R-09)."""
    conditions = []

    if board is not None and board.strip():
        clean_board = board.strip()
        if clean_board not in _BOARD_FILTER_VALUES:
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
        if clean_board == "unknown":
            conditions.append(Coach.board.is_(None))
        else:
            conditions.append(Coach.board == clean_board)

    if status is not None and status.strip():
        clean_status = status.strip()
        if clean_status not in VALID_COACH_STATUSES:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "状态筛选值无效",
                details={
                    "fields": [
                        {"field": "status", "reason": "状态必须为 active、leave 或 disabled"}
                    ]
                },
            )
        conditions.append(Coach.status == clean_status)

    if login_state is not None and login_state.strip():
        clean_login_state = login_state.strip()
        if clean_login_state not in VALID_LOGIN_STATES:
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
        if clean_login_state == "disabled":
            conditions.append(Coach.status == "disabled")
        elif clean_login_state == "no_phone":
            conditions.append(and_(Coach.status != "disabled", Coach.phone_hmac.is_(None)))
        elif clean_login_state == "no_pin":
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

    if q is not None and q.strip():
        clean_q = q.strip()
        pattern = f"%{clean_q}%"
        search_clauses = [
            Coach.name.ilike(pattern),
            Coach.staff_no.ilike(pattern),
            Coach.phone_last4.ilike(pattern),
        ]
        if is_valid_phone(clean_q):
            search_clauses.append(
                Coach.phone_hmac == compute_phone_hmac(clean_q, settings.phone_hmac_key)
            )
        conditions.append(or_(*search_clauses))

    count_stmt = apply_coach_scope(
        select(func.count(Coach.id)),
        auth.admin,
        req_branch=branch,
        req_team=team,
    )
    list_stmt = apply_coach_scope(
        select(Coach).order_by(Coach.id.asc()),
        auth.admin,
        req_branch=branch,
        req_team=team,
    )
    if conditions:
        count_stmt = count_stmt.where(*conditions)
        list_stmt = list_stmt.where(*conditions)

    total = int(db.scalar(count_stmt) or 0)
    offset = (page - 1) * page_size
    coaches = db.scalars(list_stmt.offset(offset).limit(page_size)).all()

    return {
        "items": [
            serialize_coach(c, data_enc_key_bytes=settings.data_enc_key_bytes) for c in coaches
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/api/admin/coaches/initial-pins")
def download_initial_pins(
    payload: InitialPinsExportRequest | None = Body(default=None),
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> Response:
    """Regenerate initial PINs for unchanged loginable coaches and return in-memory xlsx (R-04)."""
    xlsx_bytes, filename = export_initial_pins(
        db,
        settings=settings,
        admin=auth.admin,
        branch=payload.branch if payload is not None else None,
        team=payload.team if payload is not None else None,
        client_ip=client_ip,
        now=now,
    )
    return build_xlsx_response(
        xlsx_bytes,
        filename=filename,
        ascii_fallback="initial-pins.xlsx",
    )


@router.get("/api/admin/coaches/{coach_id}")
def get_coach_detail(
    coach_id: int,
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Fetch a single coach within the caller's scope; out-of-scope returns 404 (R-08)."""
    coach = db.scalar(select(Coach).where(Coach.id == coach_id))
    if coach is None or not coach_in_scope(auth.admin, coach):
        raise AppError(ErrorCode.NOT_FOUND, "教练不存在")
    return serialize_coach(coach, data_enc_key_bytes=settings.data_enc_key_bytes)


@router.patch("/api/admin/coaches/{coach_id}")
def update_coach(
    coach_id: int,
    payload: CoachUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Update a single coach (admin only). Preserves PIN and exam/progress records on phone change."""
    target = db.scalar(
        select(Coach)
        .where(Coach.id == coach_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "教练不存在")

    fields_set = payload.model_fields_set
    field_errors: list[dict[str, str]] = []

    new_phone_supplied = "phone" in fields_set
    new_phone_clean: str | None = None
    if new_phone_supplied:
        new_phone_clean = _clean_optional_str(payload.phone)
        if new_phone_clean is not None and not is_valid_phone(new_phone_clean):
            field_errors.append(
                {"field": "phone", "reason": "手机号格式不正确，需为 11 位中国大陆手机号"}
            )

    new_status = target.status
    if "status" in fields_set:
        clean_status = _clean_optional_str(payload.status)
        if clean_status not in VALID_COACH_STATUSES:
            field_errors.append(
                {"field": "status", "reason": "状态必须为 active、leave 或 disabled"}
            )
        else:
            new_status = clean_status

    new_board = target.board
    board_supplied = "board" in fields_set
    if board_supplied:
        clean_board = _clean_optional_str(payload.board)
        if clean_board is None:
            new_board = None
        elif clean_board in VALID_COACH_BOARDS:
            new_board = clean_board
        else:
            field_errors.append(
                {"field": "board", "reason": "板型必须为 snowboard、ski 或 both"}
            )

    new_branch = target.branch
    if "branch" in fields_set:
        clean_branch = _clean_optional_str(payload.branch)
        if clean_branch is None:
            field_errors.append({"field": "branch", "reason": "分校不能为空"})
        else:
            new_branch = clean_branch

    new_team = target.team
    if "team" in fields_set:
        new_team = _clean_optional_str(payload.team)

    new_name = target.name
    if "name" in fields_set:
        clean_name = _clean_optional_str(payload.name)
        if clean_name is None:
            field_errors.append({"field": "name", "reason": "姓名不能为空"})
        else:
            new_name = clean_name

    new_staff_no = target.staff_no
    if "staff_no" in fields_set:
        new_staff_no = _clean_optional_str(payload.staff_no)

    new_grade = target.grade
    if "grade" in fields_set:
        new_grade = _clean_optional_str(payload.grade)

    new_duty = target.duty
    if "duty" in fields_set:
        new_duty = _clean_optional_str(payload.duty)

    if field_errors:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            field_errors[0]["reason"],
            details={"fields": field_errors},
        )

    changes: dict[str, dict[str, Any]] = {}
    should_revoke_sessions = False
    updated_phone_masked: str | None = None

    if new_phone_supplied:
        old_masked = mask_encrypted_phone(target.phone_enc, settings.data_enc_key_bytes)
        if new_phone_clean is None:
            if target.phone_hmac is not None:
                target.phone_hmac = None
                target.phone_enc = None
                target.phone_last4 = None
                changes["contact"] = {"before": old_masked, "after": None}
                # R-03: without a phone, coach can no longer log in -> revoke active session
                should_revoke_sessions = True
        else:
            new_hmac = compute_phone_hmac(new_phone_clean, settings.phone_hmac_key)
            if new_hmac != target.phone_hmac:
                dup_id = db.scalar(
                    select(Coach.id).where(
                        Coach.phone_hmac == new_hmac,
                        Coach.id != target.id,
                    )
                )
                if dup_id is not None:
                    raise AppError(ErrorCode.DUPLICATE, "该手机号已被其他教练使用")
                target.phone_hmac = new_hmac
                target.phone_enc = encrypt_phone(new_phone_clean, settings.data_enc_key_bytes)
                target.phone_last4 = new_phone_clean[-4:]
                updated_phone_masked = mask_phone(new_phone_clean)
                changes["contact"] = {
                    "before": old_masked,
                    "after": updated_phone_masked,
                }

    if new_status != target.status:
        changes["status"] = {"before": target.status, "after": new_status}
        target.status = new_status
        if new_status == "disabled":
            should_revoke_sessions = True

    if board_supplied and new_board != target.board:
        changes["board"] = {"before": target.board, "after": new_board}
        target.board = new_board
        target.board_raw = _BOARD_CANONICAL_LABELS[new_board] if new_board is not None else None

    if new_branch != target.branch:
        changes["branch"] = {"before": target.branch, "after": new_branch}
        target.branch = new_branch

    if new_team != target.team:
        changes["team"] = {"before": target.team, "after": new_team}
        target.team = new_team

    if new_name != target.name:
        changes["name"] = {"before": target.name, "after": new_name}
        target.name = new_name

    if new_staff_no != target.staff_no:
        changes["staff_no"] = {"before": target.staff_no, "after": new_staff_no}
        target.staff_no = new_staff_no

    if new_grade != target.grade:
        changes["grade"] = {"before": target.grade, "after": new_grade}
        target.grade = new_grade

    if new_duty != target.duty:
        changes["duty"] = {"before": target.duty, "after": new_duty}
        target.duty = new_duty

    if changes:
        target.updated_at = now

    # R-07: disabling a coach (or clearing their phone) immediately revokes all active sessions
    if should_revoke_sessions or target.status == "disabled":
        revoke_coach_sessions(db, coach_ids=[target.id], reason="disabled", now=now)

    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_phone_unique_violation(exc):
            raise AppError(ErrorCode.DUPLICATE, "该手机号已被其他教练使用") from exc
        raise

    audit_detail: dict[str, Any] = {
        "coach_name": target.name,
        "staff_no": target.staff_no,
        "changes": changes,
    }
    if updated_phone_masked is not None:
        audit_detail["phone_masked"] = updated_phone_masked

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="coach.update",
        target_type="coach",
        target_id=target.id,
        detail=audit_detail,
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(target)
    return serialize_coach(target, data_enc_key_bytes=settings.data_enc_key_bytes)


@router.post("/api/admin/coaches/{coach_id}/reset-pin")
def reset_single_coach_pin(
    coach_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> JSONResponse:
    """Reset a single loginable coach's PIN once, revoke active sessions, and unlock (R-02, R-07)."""
    initial_pin = reset_coach_pin(
        db,
        settings=settings,
        admin=auth.admin,
        coach_id=coach_id,
        client_ip=client_ip,
        now=now,
    )
    return JSONResponse(
        status_code=200,
        content={"initial_pin": initial_pin},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )
