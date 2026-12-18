"""Coach authentication, session management, and PIN change service (R-01..R-07)."""

from __future__ import annotations

import hmac
from datetime import datetime, timedelta

from fastapi import Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import AuthSession, Coach, Exam
from app.services.crypto import (
    compute_phone_hmac,
    generate_session_token,
    hash_pin,
    hash_token,
    verify_dummy_pin,
    verify_pin,
)
from app.services.ratelimit import (
    COACH_RATE_LIMIT,
    check_ip_rate_limit,
    ensure_account_not_locked,
    normalize_ip_for_db,
    record_account_failure,
    record_login_attempt,
    reset_account_failures,
)

COACH_COOKIE_NAME = "wl_coach"
ADMIN_COOKIE_NAME = "wl_admin"
COACH_SESSION_TTL = timedelta(days=7)
COACH_COOKIE_MAX_AGE_SEC = 30 * 24 * 3600
ADMIN_SESSION_TTL = timedelta(hours=8)
LAST_SEEN_UPDATE_INTERVAL = timedelta(seconds=60)
WEAK_PINS = frozenset({"123456", "654321"})
MAX_USER_AGENT_LEN = 512


def set_coach_cookie(response: Response, token: str, settings: Settings) -> None:
    """Set the HttpOnly coach session cookie with configured Secure flag."""
    response.set_cookie(
        key=COACH_COOKIE_NAME,
        value=token,
        max_age=COACH_COOKIE_MAX_AGE_SEC,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def clear_coach_cookie(response: Response, settings: Settings) -> None:
    """Clear the coach session cookie."""
    response.delete_cookie(
        key=COACH_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def validate_new_pin(old_pin: str, new_pin: str) -> str | None:
    """Validate new coach PIN per R-01 and R-02; returns Chinese reason or None."""
    if len(new_pin) != 6 or not (new_pin.isascii() and new_pin.isdigit()):
        return "新 PIN 必须为 6 位数字"
    if new_pin == old_pin:
        return "新 PIN 不能与旧 PIN 相同"
    if len(set(new_pin)) == 1:
        return "新 PIN 不能为 6 个相同数字"
    if new_pin in WEAK_PINS:
        return "新 PIN 过于简单，不能使用常见连续数字"
    return None


def _is_unique_coach_session_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    diag = getattr(orig, "diag", None)
    if getattr(diag, "constraint_name", None) == "sessions_one_per_coach":
        return True
    return "sessions_one_per_coach" in str(orig)


def _create_coach_session_with_retry(
    db: Session,
    *,
    coach_id: int,
    phone_digest: bytes,
    device_id: str | None,
    client_ip: str,
    user_agent: str | None,
    now: datetime,
) -> tuple[Coach, AuthSession, str]:
    """Revoke old active coach session(s) and create a new one atomically (R-06).

    Locks the coach row FOR UPDATE to serialize concurrent logins, and retries
    once if the partial unique index sessions_one_per_coach still raises IntegrityError.
    """
    db_ip = normalize_ip_for_db(client_ip)
    clean_ua = user_agent[:MAX_USER_AGENT_LEN] if user_agent else None
    clean_device = device_id.strip()[:128] if device_id else None

    for attempt in range(2):
        try:
            locked_coach = db.scalar(
                select(Coach)
                .where(Coach.id == coach_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                locked_coach is None
                or locked_coach.status == "disabled"
                or locked_coach.pin_hash is None
                or locked_coach.phone_hmac is None
            ):
                db.rollback()
                raise AppError(ErrorCode.AUTH_FAILED)

            ensure_account_not_locked(locked_coach, now=now)
            reset_account_failures(locked_coach, now=now)

            db.execute(
                update(AuthSession)
                .where(
                    AuthSession.coach_id == locked_coach.id,
                    AuthSession.revoked_at.is_(None),
                )
                .values(revoked_at=now, revoke_reason="replaced")
            )

            token = generate_session_token()
            new_session = AuthSession(
                token_hash=hash_token(token),
                coach_id=locked_coach.id,
                admin_id=None,
                device_id=clean_device,
                ip=db_ip,
                user_agent=clean_ua,
                created_at=now,
                last_seen_at=now,
                expires_at=now + COACH_SESSION_TTL,
            )
            db.add(new_session)
            record_login_attempt(
                db,
                kind=COACH_RATE_LIMIT.kind,
                identifier_hash=phone_digest,
                client_ip=client_ip,
                success=True,
                now=now,
            )
            db.commit()
            return locked_coach, new_session, token
        except IntegrityError as exc:
            db.rollback()
            if attempt == 0 and _is_unique_coach_session_violation(exc):
                continue
            raise

    raise AppError(ErrorCode.INTERNAL_ERROR)


def authenticate_coach(
    db: Session,
    *,
    settings: Settings,
    phone: str,
    name: str,
    pin: str,
    device_id: str | None,
    client_ip: str,
    user_agent: str | None,
    now: datetime,
) -> tuple[Coach, AuthSession, str]:
    """Authenticate coach with phone + name + 6-digit PIN (R-01, R-03, R-05, R-06)."""
    check_ip_rate_limit(db, policy=COACH_RATE_LIMIT, client_ip=client_ip, now=now)

    clean_phone = phone.strip()
    clean_name = name.strip()
    phone_digest = compute_phone_hmac(clean_phone, settings.phone_hmac_key)

    coach = db.scalar(select(Coach).where(Coach.phone_hmac == phone_digest))

    # Non-existent phone, disabled coach, or coach without PIN: run dummy hash for
    # timing equalization and return the exact same AUTH_FAILED without leaking status.
    if coach is None or coach.status == "disabled" or coach.pin_hash is None:
        verify_dummy_pin(pin, settings.pin_pepper)
        record_login_attempt(
            db,
            kind=COACH_RATE_LIMIT.kind,
            identifier_hash=phone_digest,
            client_ip=client_ip,
            success=False,
            now=now,
        )
        db.commit()
        raise AppError(ErrorCode.AUTH_FAILED)

    # Check account lockout before verifying PIN (R-05)
    ensure_account_not_locked(coach, now=now)

    # Always run Argon2 verification even if name mismatches to equalize timing
    pin_ok = verify_pin(pin, coach.pin_hash, settings.pin_pepper)
    name_ok = hmac.compare_digest(
        coach.name.strip().encode("utf-8"),
        clean_name.encode("utf-8"),
    )

    if not (pin_ok and name_ok):
        locked_coach = db.scalar(
            select(Coach)
            .where(Coach.id == coach.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_coach is not None:
            ensure_account_not_locked(locked_coach, now=now)
            record_account_failure(locked_coach, policy=COACH_RATE_LIMIT, now=now)
        record_login_attempt(
            db,
            kind=COACH_RATE_LIMIT.kind,
            identifier_hash=phone_digest,
            client_ip=client_ip,
            success=False,
            now=now,
        )
        db.commit()
        raise AppError(ErrorCode.AUTH_FAILED)

    return _create_coach_session_with_retry(
        db,
        coach_id=coach.id,
        phone_digest=phone_digest,
        device_id=device_id,
        client_ip=client_ip,
        user_agent=user_agent,
        now=now,
    )


def validate_coach_session(
    db: Session,
    *,
    token: str | None,
    now: datetime,
) -> tuple[Coach, AuthSession, bool]:
    """Validate wl_coach cookie token and refresh last_seen_at at most once per minute.

    Returns (coach, session, session_refreshed).
    """
    if not token:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    token_digest = hash_token(token)
    auth_session = db.scalar(
        select(AuthSession).where(
            AuthSession.token_hash == token_digest,
            AuthSession.coach_id.is_not(None),
        )
    )
    if auth_session is None:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    if auth_session.revoked_at is not None:
        if auth_session.revoke_reason == "replaced":
            raise AppError(ErrorCode.SESSION_REPLACED)
        raise AppError(ErrorCode.AUTH_REQUIRED)

    # 7-day inactivity timeout (R-07)
    if now >= auth_session.expires_at or (now - auth_session.last_seen_at) >= COACH_SESSION_TTL:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    coach = db.scalar(select(Coach).where(Coach.id == auth_session.coach_id))
    if coach is None or coach.status == "disabled" or coach.phone_hmac is None:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    refreshed = False
    if (now - auth_session.last_seen_at) >= LAST_SEEN_UPDATE_INTERVAL:
        auth_session.last_seen_at = now
        auth_session.expires_at = now + COACH_SESSION_TTL
        db.commit()
        refreshed = True

    return coach, auth_session, refreshed


def change_coach_pin(
    db: Session,
    *,
    settings: Settings,
    coach_id: int,
    old_pin: str,
    new_pin: str,
    now: datetime,
) -> None:
    """Change coach PIN per R-02 while preserving the current session."""
    validation_error = validate_new_pin(old_pin, new_pin)
    if validation_error is not None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            validation_error,
            details={"fields": [{"field": "new_pin", "reason": validation_error}]},
        )

    coach = db.scalar(
        select(Coach)
        .where(Coach.id == coach_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if coach is None or coach.status == "disabled" or coach.pin_hash is None:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    if not verify_pin(old_pin, coach.pin_hash, settings.pin_pepper):
        raise AppError(ErrorCode.AUTH_FAILED, "原 PIN 不正确")

    coach.pin_hash = hash_pin(new_pin, settings.pin_pepper)
    coach.pin_must_change = False
    coach.updated_at = now
    db.commit()


def logout_coach_session(
    db: Session,
    *,
    session_id: int,
    now: datetime,
) -> None:
    """Revoke the active coach session with reason 'logout'."""
    db.execute(
        update(AuthSession)
        .where(
            AuthSession.id == session_id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason="logout")
    )
    db.commit()


def get_coach_open_exam_id(db: Session, *, coach_id: int) -> int | None:
    """Return the coach's currently open exam id, or None."""
    return db.scalar(
        select(Exam.id).where(
            Exam.coach_id == coach_id,
            Exam.submitted_at.is_(None),
        )
    )


def serialize_coach_summary(coach: Coach) -> dict[str, object]:
    """Serialize coach identity fields without sensitive attributes."""
    return {
        "id": coach.id,
        "name": coach.name,
        "branch": coach.branch,
        "team": coach.team,
    }
