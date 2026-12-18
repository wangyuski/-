"""Admin account management endpoints (admin role only; R-07, R-08, api.md §6-7)."""

from __future__ import annotations

import secrets
import string
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import AdminAuth, get_client_ip, get_now, require_admin
from app.errors import AppError, ErrorCode
from app.models import AdminUser, AuthSession
from app.services.audit import write_audit
from app.services.crypto import hash_password

router = APIRouter(tags=["admin_users"])

VALID_ADMIN_ROLES = frozenset({"admin", "branch_head", "team_lead"})

_SYS_RANDOM = secrets.SystemRandom()
_UPPER = string.ascii_uppercase
_LOWER = string.ascii_lowercase
_DIGITS = string.digits
_SYMBOLS = "!@#$%^&*-_=+"
_ALL_PW_CHARS = _UPPER + _LOWER + _DIGITS + _SYMBOLS


class AdminUserCreateRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=100)
    role: str = Field(min_length=1, max_length=32)
    scope_branch: str | None = Field(default=None, max_length=100)
    scope_team: str | None = Field(default=None, max_length=100)


class AdminUserUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=100)
    active: bool | None = None
    scope_branch: str | None = Field(default=None, max_length=100)
    scope_team: str | None = Field(default=None, max_length=100)


def generate_initial_password(length: int = 16) -> str:
    """Generate a high-entropy random initial password (>= 12 chars)."""
    if length < 12:
        raise ValueError("初始密码长度至少为 12 位")
    chars = [
        secrets.choice(_UPPER),
        secrets.choice(_LOWER),
        secrets.choice(_DIGITS),
        secrets.choice(_SYMBOLS),
        *(secrets.choice(_ALL_PW_CHARS) for _ in range(length - 4)),
    ]
    _SYS_RANDOM.shuffle(chars)
    return "".join(chars)


def _format_dt(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _validate_role_scope(
    role: str,
    scope_branch: str | None,
    scope_team: str | None,
) -> list[dict[str, str]]:
    """Validate role and scope_branch/scope_team consistency with admin_scope_ck."""
    errors: list[dict[str, str]] = []
    if role not in VALID_ADMIN_ROLES:
        errors.append({"field": "role", "reason": "角色必须为 admin、branch_head 或 team_lead"})
        return errors

    if role == "admin":
        if scope_branch is not None:
            errors.append({"field": "scope_branch", "reason": "管理员不能绑定分校"})
        if scope_team is not None:
            errors.append({"field": "scope_team", "reason": "管理员不能绑定队伍"})
    elif role == "branch_head":
        if scope_branch is None:
            errors.append({"field": "scope_branch", "reason": "分校长必须指定分校"})
        if scope_team is not None:
            errors.append({"field": "scope_team", "reason": "分校长不能绑定队伍"})
    elif role == "team_lead":
        if scope_branch is None:
            errors.append({"field": "scope_branch", "reason": "队长必须指定分校"})
        if scope_team is None:
            errors.append({"field": "scope_team", "reason": "队长必须指定队伍"})

    return errors


def serialize_admin_user(user: AdminUser) -> dict[str, Any]:
    """Serialize an AdminUser for management API responses (never exposes password_hash)."""
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "scope_branch": user.scope_branch,
        "scope_team": user.scope_team,
        "active": user.active,
        "must_change_password": user.must_change_password,
        "created_at": _format_dt(user.created_at),
        "updated_at": _format_dt(user.updated_at),
    }


def _revoke_all_admin_sessions(
    db: Session,
    *,
    admin_id: int,
    reason: str,
    now: datetime,
) -> None:
    db.execute(
        update(AuthSession)
        .where(
            AuthSession.admin_id == admin_id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason=reason)
    )


def _is_username_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) or ""
    if "username" in constraint_name:
        return True
    return "admin_users_username_key" in str(orig)


@router.get("/api/admin/users")
def list_admin_users(
    role: str | None = Query(default=None),
    active: bool | None = Query(default=None),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conditions = []
    if role is not None and role.strip():
        clean_role = role.strip()
        if clean_role not in VALID_ADMIN_ROLES:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "角色筛选值无效",
                details={"fields": [{"field": "role", "reason": "角色必须为 admin、branch_head 或 team_lead"}]},
            )
        conditions.append(AdminUser.role == clean_role)
    if active is not None:
        conditions.append(AdminUser.active.is_(active))
    if q is not None and q.strip():
        pattern = f"%{q.strip()}%"
        conditions.append(
            or_(
                AdminUser.username.ilike(pattern),
                AdminUser.display_name.ilike(pattern),
            )
        )

    count_stmt = select(func.count(AdminUser.id))
    list_stmt = select(AdminUser).order_by(AdminUser.id.asc())
    if conditions:
        count_stmt = count_stmt.where(*conditions)
        list_stmt = list_stmt.where(*conditions)

    total = int(db.scalar(count_stmt) or 0)
    offset = (page - 1) * page_size
    users = db.scalars(list_stmt.offset(offset).limit(page_size)).all()

    return {
        "items": [serialize_admin_user(u) for u in users],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/api/admin/users", status_code=status.HTTP_201_CREATED)
def create_admin_user(
    payload: AdminUserCreateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    clean_username = payload.username.strip()
    clean_display = payload.display_name.strip()
    clean_role = payload.role.strip()
    clean_branch = _clean_optional_str(payload.scope_branch)
    clean_team = _clean_optional_str(payload.scope_team)

    field_errors: list[dict[str, str]] = []
    if not clean_username:
        field_errors.append({"field": "username", "reason": "用户名不能为空"})
    elif any(ch.isspace() for ch in clean_username):
        field_errors.append({"field": "username", "reason": "用户名不能包含空白字符"})
    if not clean_display:
        field_errors.append({"field": "display_name", "reason": "显示名称不能为空"})
    field_errors.extend(_validate_role_scope(clean_role, clean_branch, clean_team))

    if field_errors:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            field_errors[0]["reason"],
            details={"fields": field_errors},
        )

    existing = db.scalar(select(AdminUser.id).where(AdminUser.username == clean_username))
    if existing is not None:
        raise AppError(ErrorCode.DUPLICATE, "用户名已存在")

    initial_password = generate_initial_password()
    user = AdminUser(
        username=clean_username,
        display_name=clean_display,
        password_hash=hash_password(initial_password),
        must_change_password=True,
        role=clean_role,
        scope_branch=clean_branch,
        scope_team=clean_team,
        active=True,
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_username_unique_violation(exc):
            raise AppError(ErrorCode.DUPLICATE, "用户名已存在") from exc
        raise

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="user.create",
        target_type="admin_user",
        target_id=user.id,
        detail={
            "username": user.username,
            "display_name": user.display_name,
            "role": user.role,
            "scope_branch": user.scope_branch,
            "scope_team": user.scope_team,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(user)

    result = serialize_admin_user(user)
    result["initial_password"] = initial_password
    return result


@router.patch("/api/admin/users/{user_id}")
def update_admin_user(
    user_id: int,
    payload: AdminUserUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    target = db.scalar(
        select(AdminUser)
        .where(AdminUser.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "账号不存在")

    fields_set = payload.model_fields_set
    field_errors: list[dict[str, str]] = []

    new_display = target.display_name
    if "display_name" in fields_set:
        if payload.display_name is None or not payload.display_name.strip():
            field_errors.append({"field": "display_name", "reason": "显示名称不能为空"})
        else:
            new_display = payload.display_name.strip()

    new_active = target.active
    if "active" in fields_set:
        if payload.active is None:
            field_errors.append({"field": "active", "reason": "active 必须为布尔值"})
        else:
            new_active = payload.active

    new_branch = target.scope_branch
    if "scope_branch" in fields_set:
        new_branch = _clean_optional_str(payload.scope_branch)

    new_team = target.scope_team
    if "scope_team" in fields_set:
        new_team = _clean_optional_str(payload.scope_team)

    field_errors.extend(_validate_role_scope(target.role, new_branch, new_team))
    if field_errors:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            field_errors[0]["reason"],
            details={"fields": field_errors},
        )

    # Guardrails: cannot disable self, cannot disable the last active admin
    if new_active is False:
        if target.id == auth.admin.id:
            raise AppError(ErrorCode.INVALID_STATE, "不能停用当前登录的账号")
        if target.role == "admin" and target.active:
            active_admin_ids = db.scalars(
                select(AdminUser.id)
                .where(AdminUser.role == "admin", AdminUser.active.is_(True))
                .with_for_update()
            ).all()
            if len(active_admin_ids) <= 1:
                raise AppError(ErrorCode.INVALID_STATE, "至少需要保留 1 个启用的管理员账号")

    changes: dict[str, dict[str, Any]] = {}
    if new_display != target.display_name:
        changes["display_name"] = {"before": target.display_name, "after": new_display}
        target.display_name = new_display
    if new_active != target.active:
        changes["active"] = {"before": target.active, "after": new_active}
        target.active = new_active
    if new_branch != target.scope_branch:
        changes["scope_branch"] = {"before": target.scope_branch, "after": new_branch}
        target.scope_branch = new_branch
    if new_team != target.scope_team:
        changes["scope_team"] = {"before": target.scope_team, "after": new_team}
        target.scope_team = new_team

    if changes:
        target.updated_at = now

    # R-07: disabling an account immediately revokes all its active sessions in the same tx
    if not target.active:
        _revoke_all_admin_sessions(db, admin_id=target.id, reason="disabled", now=now)

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="user.update",
        target_type="admin_user",
        target_id=target.id,
        detail={
            "username": target.username,
            "changes": changes,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(target)
    return serialize_admin_user(target)


@router.post("/api/admin/users/{user_id}/reset-password")
def reset_admin_user_password(
    user_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, str]:
    target = db.scalar(
        select(AdminUser)
        .where(AdminUser.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "账号不存在")

    initial_password = generate_initial_password()
    target.password_hash = hash_password(initial_password)
    target.must_change_password = True
    target.failed_count = 0
    target.locked_until = None
    target.updated_at = now

    # R-07: password reset immediately revokes all active sessions in the same transaction
    _revoke_all_admin_sessions(db, admin_id=target.id, reason="password_reset", now=now)

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="user.password_reset",
        target_type="admin_user",
        target_id=target.id,
        detail={"username": target.username},
        ip=client_ip,
        at=now,
    )
    db.commit()
    return {"initial_password": initial_password}
