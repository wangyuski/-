"""Coach initial PIN generation, single-coach reset, and batch xlsx export (R-02..R-04, R-07)."""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import AdminUser, Coach
from app.services.audit import write_audit
from app.services.auth import WEAK_PINS
from app.services.crypto import hash_pin, mask_encrypted_phone, verify_pin
from app.services.export import SHANGHAI_TZ, build_xlsx
from app.services.roster import revoke_coach_sessions
from app.services.scope import apply_coach_scope, format_scope_label

INITIAL_PINS_SHEET_NAME = "初始PIN"
INITIAL_PINS_HEADERS: tuple[str, ...] = (
    "姓名",
    "手机号末四位",
    "分校",
    "队伍",
    "初始 PIN",
)


def is_forbidden_pin(pin: str) -> bool:
    """Return True if pin violates R-01/R-02 format or forbidden PIN rules."""
    if len(pin) != 6 or not (pin.isascii() and pin.isdigit()):
        return True
    if len(set(pin)) == 1:
        return True
    if pin in WEAK_PINS:
        return True
    return False


def generate_initial_pin() -> str:
    """Generate a cryptographically random 6-digit PIN excluding R-02 forbidden values."""
    while True:
        candidate = f"{secrets.randbelow(1_000_000):06d}"
        if not is_forbidden_pin(candidate):
            return candidate


def is_coach_loginable(coach: Coach) -> bool:
    """Return True iff coach has a phone and is not disabled (R-03)."""
    return coach.phone_hmac is not None and coach.status != "disabled"


def _clean_optional_filter(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _exporter_label(admin: AdminUser) -> str:
    display = (admin.display_name or "").strip()
    if display and display != admin.username:
        return f"{display}（{admin.username}）"
    return display or admin.username


def reset_coach_pin(
    db: Session,
    *,
    settings: Settings,
    admin: AdminUser,
    coach_id: int,
    client_ip: str,
    now: datetime,
) -> str:
    """Reset a single loginable coach's PIN, unlock account, revoke sessions, and audit (R-02, R-07).

    Returns the newly generated plaintext initial PIN ONCE; never persists or logs it.
    """
    coach = db.scalar(
        select(Coach)
        .where(Coach.id == coach_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if coach is None:
        raise AppError(ErrorCode.NOT_FOUND, "教练不存在")

    if not is_coach_loginable(coach):
        if coach.status == "disabled":
            raise AppError(ErrorCode.INVALID_STATE, "已停用的教练不可登录，无法重置 PIN")
        raise AppError(ErrorCode.INVALID_STATE, "该教练未填写手机号，不可登录，无法重置 PIN")

    # Generate a new valid initial PIN distinct from any existing PIN
    new_pin = generate_initial_pin()
    if coach.pin_hash is not None:
        while verify_pin(new_pin, coach.pin_hash, settings.pin_pepper):
            new_pin = generate_initial_pin()

    was_locked = coach.failed_count > 0 or (
        coach.locked_until is not None and coach.locked_until > now
    )

    coach.pin_hash = hash_pin(new_pin, settings.pin_pepper)
    coach.pin_must_change = True
    coach.failed_count = 0
    coach.locked_until = None
    coach.updated_at = now

    # R-07: PIN reset immediately invalidates all active sessions for this coach
    revoke_coach_sessions(db, coach_ids=[coach.id], reason="pin_reset", now=now)

    audit_detail: dict[str, Any] = {
        "coach_name": coach.name,
        "staff_no": coach.staff_no,
        "branch": coach.branch,
        "team": coach.team,
        "phone_masked": mask_encrypted_phone(coach.phone_enc, settings.data_enc_key_bytes),
        "unlocked": was_locked,
    }
    write_audit(
        db,
        actor_type="admin",
        actor_id=admin.id,
        action="coach.pin_reset",
        target_type="coach",
        target_id=coach.id,
        detail=audit_detail,
        ip=client_ip,
        at=now,
    )
    db.commit()
    return new_pin


def export_initial_pins(
    db: Session,
    *,
    settings: Settings,
    admin: AdminUser,
    branch: str | None,
    team: str | None,
    client_ip: str,
    now: datetime,
) -> tuple[bytes, str]:
    """Regenerate initial PINs for loginable coaches who have not changed PIN yet and build xlsx (R-04).

    Coaches who already changed their own PIN (pin_must_change=False and pin_hash IS NOT NULL),
    disabled coaches, and coaches without phone numbers are strictly untouched and excluded.
    The workbook is built purely in memory (never written to disk), and plaintext PINs are
    never persisted in the database or audit logs.
    """
    clean_branch = _clean_optional_filter(branch)
    clean_team = _clean_optional_filter(team)

    stmt = apply_coach_scope(
        select(Coach).where(
            Coach.phone_hmac.is_not(None),
            Coach.status != "disabled",
            or_(Coach.pin_must_change.is_(True), Coach.pin_hash.is_(None)),
        ),
        admin,
        req_branch=clean_branch,
        req_team=clean_team,
    ).order_by(Coach.id.asc()).with_for_update()

    matched_coaches = list(db.scalars(stmt).all())

    # Sort deterministically for printing/distribution after acquiring row locks in id order
    sorted_coaches = sorted(
        matched_coaches,
        key=lambda c: (c.branch, c.team or "", c.name, c.id),
    )

    export_rows: list[tuple[str, str, str, str, str]] = []
    matched_ids: list[int] = []
    for coach in sorted_coaches:
        plain_pin = generate_initial_pin()
        coach.pin_hash = hash_pin(plain_pin, settings.pin_pepper)
        coach.pin_must_change = True
        coach.failed_count = 0
        coach.locked_until = None
        coach.updated_at = now

        matched_ids.append(coach.id)
        export_rows.append(
            (
                coach.name,
                coach.phone_last4 or "",
                coach.branch,
                coach.team or "",
                plain_pin,
            )
        )

    # R-07: invalidate any active sessions for coaches whose initial PIN was regenerated
    if matched_ids:
        revoke_coach_sessions(db, coach_ids=matched_ids, reason="pin_reset", now=now)

    scope_label = format_scope_label(
        admin,
        req_branch=clean_branch,
        req_team=clean_team,
    )

    write_audit(
        db,
        actor_type="admin",
        actor_id=admin.id,
        action="coach.initial_pins_export",
        target_type="coach",
        target_id=None,
        detail={
            "scope": scope_label,
            "filters": {
                "branch": clean_branch,
                "team": clean_team,
            },
            "count": len(export_rows),
        },
        ip=client_ip,
        at=now,
    )
    db.flush()

    # Build the .xlsx in memory before committing so any generation failure rolls back cleanly
    xlsx_bytes = build_xlsx(
        sheet_name=INITIAL_PINS_SHEET_NAME,
        headers=INITIAL_PINS_HEADERS,
        rows=export_rows,
        exporter=_exporter_label(admin),
        exported_at=now,
        scope=scope_label,
        extra_info=f"共 {len(export_rows)} 人",
    )

    db.commit()

    ts_part = now.astimezone(SHANGHAI_TZ).strftime("%Y%m%d-%H%M%S")
    scope_part = scope_label.replace(" / ", "-").replace("/", "-")
    filename = f"初始PIN-{scope_part}-{ts_part}.xlsx"
    return xlsx_bytes, filename
