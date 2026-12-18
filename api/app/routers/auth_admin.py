"""Admin authentication endpoints: login, password change, logout, and /api/admin/me."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import (
    AdminAuth,
    get_app_settings,
    get_client_ip,
    get_now,
    require_any_admin_allow_password_change,
)
from app.errors import AppError, ErrorCode
from app.models import AdminUser, AuthSession
from app.services.audit import write_audit
from app.services.auth import (
    ADMIN_COOKIE_NAME,
    ADMIN_SESSION_TTL,
    MAX_USER_AGENT_LEN,
)
from app.services.crypto import (
    generate_session_token,
    hash_identifier,
    hash_password,
    hash_token,
    verify_dummy_password,
    verify_password,
)
from app.services.ratelimit import (
    ADMIN_RATE_LIMIT,
    check_ip_rate_limit,
    ensure_account_not_locked,
    normalize_ip_for_db,
    record_account_failure,
    record_login_attempt,
    reset_account_failures,
)

router = APIRouter(tags=["auth_admin"])

ADMIN_COOKIE_MAX_AGE_SEC = 7 * 24 * 3600
MIN_ADMIN_PASSWORD_LEN = 10


class AdminLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class AdminPasswordChangeRequest(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


def set_admin_cookie(response: Response, token: str, settings: Settings) -> None:
    """Set the HttpOnly admin session cookie with configured Secure flag."""
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=token,
        max_age=ADMIN_COOKIE_MAX_AGE_SEC,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def clear_admin_cookie(response: Response, settings: Settings) -> None:
    """Clear the admin session cookie."""
    response.delete_cookie(
        key=ADMIN_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def serialize_admin_summary(admin: AdminUser) -> dict[str, object]:
    """Serialize admin identity fields for /api/auth/admin/login and /api/admin/me."""
    return {
        "id": admin.id,
        "display_name": admin.display_name,
        "role": admin.role,
        "scope_branch": admin.scope_branch,
        "scope_team": admin.scope_team,
    }


def validate_new_admin_password(old_password: str, new_password: str) -> str | None:
    """Validate new admin password per api.md §2 (at least 10 chars, not blank, not unchanged)."""
    if len(new_password) < MIN_ADMIN_PASSWORD_LEN:
        return f"新密码长度至少为 {MIN_ADMIN_PASSWORD_LEN} 位"
    if not new_password.strip():
        return "新密码不能全为空格"
    if new_password == old_password:
        return "新密码不能与原密码相同"
    return None


def authenticate_admin(
    db: Session,
    *,
    settings: Settings,
    username: str,
    password: str,
    client_ip: str,
    user_agent: str | None,
    now: datetime,
) -> tuple[AdminUser, AuthSession, str]:
    """Authenticate backend account with rate limiting, lockout, and audit logging (R-05..R-07)."""
    check_ip_rate_limit(db, policy=ADMIN_RATE_LIMIT, client_ip=client_ip, now=now)

    clean_username = username.strip()
    identifier_digest = hash_identifier(clean_username, settings.phone_hmac_key)
    admin = db.scalar(select(AdminUser).where(AdminUser.username == clean_username))

    # Unknown username or inactive account: run dummy Argon2id hash to equalize timing
    # and return identical 401 AUTH_FAILED without disclosing account status.
    if admin is None or not admin.active:
        verify_dummy_password(password)
        record_login_attempt(
            db,
            kind=ADMIN_RATE_LIMIT.kind,
            identifier_hash=identifier_digest,
            client_ip=client_ip,
            success=False,
            now=now,
        )
        write_audit(
            db,
            actor_type="admin",
            actor_id=admin.id if admin is not None else None,
            action="admin.login_failed",
            target_type="admin_user",
            target_id=admin.id if admin is not None else None,
            detail={"username": clean_username},
            ip=client_ip,
            at=now,
        )
        db.commit()
        raise AppError(ErrorCode.AUTH_FAILED)

    ensure_account_not_locked(admin, now=now)

    if not verify_password(password, admin.password_hash):
        locked_admin = db.scalar(
            select(AdminUser)
            .where(AdminUser.id == admin.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        failed_count = admin.failed_count + 1
        if locked_admin is not None:
            ensure_account_not_locked(locked_admin, now=now)
            record_account_failure(locked_admin, policy=ADMIN_RATE_LIMIT, now=now)
            failed_count = locked_admin.failed_count
        record_login_attempt(
            db,
            kind=ADMIN_RATE_LIMIT.kind,
            identifier_hash=identifier_digest,
            client_ip=client_ip,
            success=False,
            now=now,
        )
        write_audit(
            db,
            actor_type="admin",
            actor_id=admin.id,
            action="admin.login_failed",
            target_type="admin_user",
            target_id=admin.id,
            detail={"username": admin.username, "failed_count": failed_count},
            ip=client_ip,
            at=now,
        )
        db.commit()
        raise AppError(ErrorCode.AUTH_FAILED)

    # Lock row FOR UPDATE before creating session; do NOT revoke prior sessions (R-06 multi-device)
    locked_admin = db.scalar(
        select(AdminUser)
        .where(AdminUser.id == admin.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_admin is None or not locked_admin.active:
        db.rollback()
        raise AppError(ErrorCode.AUTH_FAILED)

    ensure_account_not_locked(locked_admin, now=now)
    reset_account_failures(locked_admin, now=now)

    token = generate_session_token()
    clean_ua = user_agent[:MAX_USER_AGENT_LEN] if user_agent else None
    new_session = AuthSession(
        token_hash=hash_token(token),
        coach_id=None,
        admin_id=locked_admin.id,
        device_id=None,
        ip=normalize_ip_for_db(client_ip),
        user_agent=clean_ua,
        created_at=now,
        last_seen_at=now,
        expires_at=now + ADMIN_SESSION_TTL,
    )
    db.add(new_session)
    record_login_attempt(
        db,
        kind=ADMIN_RATE_LIMIT.kind,
        identifier_hash=identifier_digest,
        client_ip=client_ip,
        success=True,
        now=now,
    )
    write_audit(
        db,
        actor_type="admin",
        actor_id=locked_admin.id,
        action="admin.login",
        target_type="admin_user",
        target_id=locked_admin.id,
        detail={"username": locked_admin.username, "role": locked_admin.role},
        ip=client_ip,
        at=now,
    )
    db.commit()
    return locked_admin, new_session, token


@router.post("/api/auth/admin/login")
def admin_login(
    payload: AdminLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, object]:
    admin, _session, token = authenticate_admin(
        db,
        settings=settings,
        username=payload.username,
        password=payload.password,
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
        now=now,
    )
    set_admin_cookie(response, token, settings)
    return {
        "user": serialize_admin_summary(admin),
        "must_change_password": admin.must_change_password,
    }


@router.post("/api/auth/admin/password")
def admin_change_password(
    payload: AdminPasswordChangeRequest,
    auth: AdminAuth = Depends(require_any_admin_allow_password_change),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, bool]:
    validation_error = validate_new_admin_password(payload.old_password, payload.new_password)
    if validation_error is not None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            validation_error,
            details={"fields": [{"field": "new_password", "reason": validation_error}]},
        )

    locked_admin = db.scalar(
        select(AdminUser)
        .where(AdminUser.id == auth.admin.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_admin is None or not locked_admin.active:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    if not verify_password(payload.old_password, locked_admin.password_hash):
        raise AppError(ErrorCode.AUTH_FAILED, "原密码不正确")

    locked_admin.password_hash = hash_password(payload.new_password)
    locked_admin.must_change_password = False
    locked_admin.updated_at = now

    # Keep the current session alive; revoke all other active sessions of this account (api.md §2)
    db.execute(
        update(AuthSession)
        .where(
            AuthSession.admin_id == locked_admin.id,
            AuthSession.id != auth.session.id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason="password_reset")
    )

    write_audit(
        db,
        actor_type="admin",
        actor_id=locked_admin.id,
        action="admin.password_change",
        target_type="admin_user",
        target_id=locked_admin.id,
        detail={"username": locked_admin.username},
        ip=client_ip,
        at=now,
    )
    db.commit()
    return {"ok": True}


@router.post("/api/auth/admin/logout")
def admin_logout(
    response: Response,
    auth: AdminAuth = Depends(require_any_admin_allow_password_change),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    now: datetime = Depends(get_now),
) -> dict[str, bool]:
    db.execute(
        update(AuthSession)
        .where(
            AuthSession.id == auth.session.id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason="logout")
    )
    db.commit()
    clear_admin_cookie(response, settings)
    return {"ok": True}


@router.get("/api/admin/me")
def admin_me(
    auth: AdminAuth = Depends(require_any_admin_allow_password_change),
) -> dict[str, object]:
    return {
        "user": serialize_admin_summary(auth.admin),
        "must_change_password": auth.admin.must_change_password,
    }
