"""Common FastAPI dependencies, CSRF header validation, and R-48 client IP extraction."""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import IPNetwork, Settings
from app.db import get_db
from app.errors import AppError, ErrorCode
from app.models import AdminUser, AuthSession, Coach
from app.services.auth import (
    ADMIN_COOKIE_NAME,
    ADMIN_SESSION_TTL,
    COACH_COOKIE_NAME,
    LAST_SEEN_UPDATE_INTERVAL,
    validate_coach_session,
)
from app.services.crypto import hash_token

ClockFn = Callable[[], datetime]

CSRF_HEADER_NAME = "X-Requested-With"
CSRF_HEADER_VALUE = "wanlong"
CSRF_PROTECTED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
TRUSTED_PROXY_IPS = frozenset({"127.0.0.1"})


def strip_ip_port(raw: str) -> str:
    """Strip optional port suffix from IPv4:port or [IPv6]:port strings (R-48)."""
    value = raw.strip()
    if not value:
        return ""

    # Bracketed IPv6, e.g. [2001:db8::1]:54321 or [::1]
    if value.startswith("["):
        end = value.find("]")
        if end != -1:
            remainder = value[end + 1 :]
            if remainder == "":
                return value[1:end].strip()
            if remainder.startswith(":"):
                port = remainder[1:]
                if port.isascii() and port.isdigit():
                    return value[1:end].strip()
        return value

    # Bare IPv4 or bare IPv6 (without port)
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass

    # IPv4 with port, e.g. 192.168.1.10:54321 (IIS ARR default behavior)
    if value.count(":") == 1:
        host, port = value.rsplit(":", 1)
        if port.isascii() and port.isdigit():
            return host.strip()

    return value


def _normalize_ip(raw: str) -> str | None:
    candidate = strip_ip_port(raw)
    if not candidate:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def extract_client_ip(
    peer_host: str | None,
    x_forwarded_for: str | Sequence[str] | None,
) -> str:
    """Resolve real client IP per R-48.

    - Only trust X-Forwarded-For when the direct peer IP is 127.0.0.1.
    - Combine multiple X-Forwarded-For header lines in order, pick the rightmost
      non-empty entry, and strip any valid attached port.
    - Otherwise ignore X-Forwarded-For and return the direct peer IP.
    """
    raw_peer = (peer_host or "").strip()
    normalized_peer = _normalize_ip(raw_peer) or raw_peer or "unknown"

    if normalized_peer in TRUSTED_PROXY_IPS and x_forwarded_for:
        if isinstance(x_forwarded_for, str):
            combined = x_forwarded_for
        else:
            combined = ", ".join(val for val in x_forwarded_for if val and val.strip())
        entries = [part.strip() for part in combined.split(",") if part.strip()]
        if entries:
            rightmost = entries[-1]
            forwarded_ip = _normalize_ip(rightmost)
            if forwarded_ip is not None:
                return forwarded_ip

    return normalized_peer


def get_client_ip(request: Request) -> str:
    """FastAPI dependency returning the resolved client IP address."""
    peer_host = request.client.host if request.client else None
    return extract_client_ip(peer_host, request.headers.getlist("x-forwarded-for"))


def is_lan_ip(ip_str: str, lan_cidrs: tuple[IPNetwork, ...]) -> bool:
    """Check whether an IP is loopback or belongs to configured LAN_CIDRS (R-18)."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return any(addr in network for network in lan_cidrs)


def get_app_settings(request: Request) -> Settings:
    """FastAPI dependency returning active application settings."""
    return request.app.state.settings


def utc_now() -> datetime:
    """Return current UTC timestamp."""
    return datetime.now(timezone.utc)


def get_now(request: Request) -> datetime:
    """FastAPI dependency returning current UTC time (injectable via app.state.clock)."""
    clock: ClockFn | None = getattr(request.app.state, "clock", None)
    return clock() if clock is not None else utc_now()


@dataclass(frozen=True)
class CoachAuth:
    """Authenticated coach and active session context."""

    coach: Coach
    session: AuthSession


def require_coach_allow_pin_change(
    request: Request,
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> CoachAuth:
    """Authenticate coach via wl_coach cookie; permits pin_must_change=True.

    Used only by /api/me, /api/auth/coach/pin, and /api/auth/coach/logout (R-02).
    """
    token = request.cookies.get(COACH_COOKIE_NAME)
    coach, auth_session, _ = validate_coach_session(db, token=token, now=now)
    return CoachAuth(coach=coach, session=auth_session)


def require_coach(
    auth: CoachAuth = Depends(require_coach_allow_pin_change),
) -> CoachAuth:
    """Authenticate coach and block with 403 PIN_CHANGE_REQUIRED if PIN not yet changed (R-02)."""
    if auth.coach.pin_must_change:
        raise AppError(ErrorCode.PIN_CHANGE_REQUIRED)
    return auth


@dataclass(frozen=True)
class AdminAuth:
    """Authenticated admin/branch_head/team_lead and active session context."""

    admin: AdminUser
    session: AuthSession


def validate_admin_session(
    db: Session,
    *,
    token: str | None,
    now: datetime,
) -> tuple[AdminUser, AuthSession, bool]:
    """Validate wl_admin cookie token and refresh last_seen_at at most once per minute (R-07).

    Returns (admin, session, session_refreshed).
    """
    if not token:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    token_digest = hash_token(token)
    auth_session = db.scalar(
        select(AuthSession).where(
            AuthSession.token_hash == token_digest,
            AuthSession.admin_id.is_not(None),
        )
    )
    if auth_session is None or auth_session.revoked_at is not None:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    # 8-hour inactivity timeout (R-07)
    if now >= auth_session.expires_at or (now - auth_session.last_seen_at) >= ADMIN_SESSION_TTL:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    admin = db.scalar(select(AdminUser).where(AdminUser.id == auth_session.admin_id))
    if admin is None or not admin.active:
        raise AppError(ErrorCode.AUTH_REQUIRED)

    refreshed = False
    if (now - auth_session.last_seen_at) >= LAST_SEEN_UPDATE_INTERVAL:
        auth_session.last_seen_at = now
        auth_session.expires_at = now + ADMIN_SESSION_TTL
        db.commit()
        refreshed = True

    return admin, auth_session, refreshed


def require_any_admin_allow_password_change(
    request: Request,
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> AdminAuth:
    """Authenticate any backend role via wl_admin cookie; permits must_change_password=True.

    Used by /api/admin/me, /api/auth/admin/password, and /api/auth/admin/logout.
    """
    token = request.cookies.get(ADMIN_COOKIE_NAME)
    admin, auth_session, _ = validate_admin_session(db, token=token, now=now)
    return AdminAuth(admin=admin, session=auth_session)


def require_any_admin(
    auth: AdminAuth = Depends(require_any_admin_allow_password_change),
) -> AdminAuth:
    """Authenticate any backend role (admin/branch_head/team_lead); enforce password change."""
    if auth.admin.must_change_password:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED)
    return auth


def require_admin(
    auth: AdminAuth = Depends(require_any_admin),
) -> AdminAuth:
    """Require top-level admin role; branch_head and team_lead receive 403 FORBIDDEN (R-08)."""
    if auth.admin.role != "admin":
        raise AppError(ErrorCode.FORBIDDEN)
    return auth
