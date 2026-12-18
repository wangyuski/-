"""Database-backed login rate limiting and account lockout (R-05).

All failure counters and attempt records live in PostgreSQL so multiple
uvicorn workers share the exact same limits without Redis.
"""

from __future__ import annotations

import ipaddress
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import AppError, ErrorCode
from app.models import LoginAttempt


class LockableAccount(Protocol):
    failed_count: int
    locked_until: datetime | None
    updated_at: datetime


@dataclass(frozen=True)
class RateLimitPolicy:
    kind: str
    ip_window_sec: int
    ip_max_failures: int
    account_max_failures: int
    account_lock_sec: int


COACH_RATE_LIMIT = RateLimitPolicy(
    kind="coach",
    ip_window_sec=15 * 60,
    ip_max_failures=60,
    account_max_failures=5,
    account_lock_sec=15 * 60,
)

ADMIN_RATE_LIMIT = RateLimitPolicy(
    kind="admin",
    ip_window_sec=60,
    ip_max_failures=20,
    account_max_failures=5,
    account_lock_sec=15 * 60,
)


def normalize_ip_for_db(ip_str: str | None) -> str:
    """Ensure IP value is valid for PostgreSQL inet columns."""
    if ip_str:
        try:
            return str(ipaddress.ip_address(ip_str))
        except ValueError:
            pass
    return "127.0.0.1"


def check_ip_rate_limit(
    db: Session,
    *,
    policy: RateLimitPolicy,
    client_ip: str,
    now: datetime,
) -> None:
    """Reject with 429 RATE_LIMITED when IP failures reach policy threshold."""
    db_ip = normalize_ip_for_db(client_ip)
    window_start = now - timedelta(seconds=policy.ip_window_sec)
    stmt = (
        select(LoginAttempt.at)
        .where(
            LoginAttempt.kind == policy.kind,
            LoginAttempt.ip == db_ip,
            LoginAttempt.success.is_(False),
            LoginAttempt.at > window_start,
        )
        .order_by(LoginAttempt.at.desc())
        .limit(policy.ip_max_failures)
    )
    recent_failures = db.scalars(stmt).all()
    if len(recent_failures) >= policy.ip_max_failures:
        oldest_in_window = recent_failures[-1]
        unlock_at = oldest_in_window + timedelta(seconds=policy.ip_window_sec)
        retry_after_sec = max(1, math.ceil((unlock_at - now).total_seconds()))
        raise AppError(
            ErrorCode.RATE_LIMITED,
            details={"retry_after_sec": retry_after_sec},
        )


def record_login_attempt(
    db: Session,
    *,
    kind: str,
    identifier_hash: bytes,
    client_ip: str,
    success: bool,
    now: datetime,
) -> LoginAttempt:
    """Append a login attempt row into login_attempts (caller commits)."""
    attempt = LoginAttempt(
        kind=kind,
        identifier_hash=identifier_hash,
        ip=normalize_ip_for_db(client_ip),
        success=success,
        at=now,
    )
    db.add(attempt)
    return attempt


def ensure_account_not_locked(
    account: LockableAccount,
    *,
    now: datetime,
) -> None:
    """Raise 423 ACCOUNT_LOCKED if account is currently locked."""
    if account.locked_until is not None and account.locked_until > now:
        retry_after_sec = max(1, math.ceil((account.locked_until - now).total_seconds()))
        raise AppError(
            ErrorCode.ACCOUNT_LOCKED,
            details={"retry_after_sec": retry_after_sec},
        )


def record_account_failure(
    account: LockableAccount,
    *,
    policy: RateLimitPolicy,
    now: datetime,
) -> None:
    """Increment consecutive failure count and lock account upon threshold (R-05).

    If a previous lock has already expired, reset counters before counting this failure.
    """
    if account.locked_until is not None and account.locked_until <= now:
        account.failed_count = 0
        account.locked_until = None

    account.failed_count += 1
    if account.failed_count >= policy.account_max_failures:
        account.locked_until = now + timedelta(seconds=policy.account_lock_sec)
    account.updated_at = now


def reset_account_failures(
    account: LockableAccount,
    *,
    now: datetime,
) -> None:
    """Clear failed_count and locked_until upon login success or lock expiry."""
    if account.failed_count != 0 or account.locked_until is not None:
        account.failed_count = 0
        account.locked_until = None
        account.updated_at = now
