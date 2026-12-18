"""Audit log query endpoint (admin role only; api.md §6-7)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import AdminAuth, require_admin
from app.errors import AppError, ErrorCode
from app.models import AdminUser, AuditLog, Coach
from app.services.audit import VALID_ACTOR_TYPES

router = APIRouter(tags=["audit"])


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_dt(dt: datetime) -> str:
    return _ensure_utc(dt).isoformat().replace("+00:00", "Z")


@router.get("/api/admin/audit-logs")
def list_audit_logs(
    action: str | None = Query(default=None),
    actor_type: str | None = Query(default=None),
    actor_id: int | None = Query(default=None),
    from_at: datetime | None = Query(default=None, alias="from"),
    to_at: datetime | None = Query(default=None, alias="to"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conditions = []

    if action is not None and action.strip():
        conditions.append(AuditLog.action == action.strip())

    if actor_type is not None and actor_type.strip():
        clean_actor_type = actor_type.strip()
        if clean_actor_type not in VALID_ACTOR_TYPES:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "actor_type 参数无效",
                details={
                    "fields": [
                        {
                            "field": "actor_type",
                            "reason": "actor_type 必须为 admin、coach 或 system",
                        }
                    ]
                },
            )
        conditions.append(AuditLog.actor_type == clean_actor_type)

    if actor_id is not None:
        conditions.append(AuditLog.actor_id == actor_id)

    if from_at is not None:
        conditions.append(AuditLog.at >= _ensure_utc(from_at))

    if to_at is not None:
        conditions.append(AuditLog.at <= _ensure_utc(to_at))

    count_stmt = select(func.count(AuditLog.id))
    list_stmt = select(AuditLog).order_by(AuditLog.at.desc(), AuditLog.id.desc())
    if conditions:
        count_stmt = count_stmt.where(*conditions)
        list_stmt = list_stmt.where(*conditions)

    total = int(db.scalar(count_stmt) or 0)
    offset = (page - 1) * page_size
    logs = db.scalars(list_stmt.offset(offset).limit(page_size)).all()

    admin_ids = {
        entry.actor_id
        for entry in logs
        if entry.actor_type == "admin" and entry.actor_id is not None
    }
    coach_ids = {
        entry.actor_id
        for entry in logs
        if entry.actor_type == "coach" and entry.actor_id is not None
    }

    admin_names: dict[int, str] = {}
    if admin_ids:
        rows = db.execute(
            select(AdminUser.id, AdminUser.display_name).where(AdminUser.id.in_(admin_ids))
        ).all()
        admin_names = {row.id: row.display_name for row in rows}

    coach_names: dict[int, str] = {}
    if coach_ids:
        rows = db.execute(select(Coach.id, Coach.name).where(Coach.id.in_(coach_ids))).all()
        coach_names = {row.id: row.name for row in rows}

    items: list[dict[str, Any]] = []
    for entry in logs:
        actor_name: str | None = None
        if entry.actor_type == "admin" and entry.actor_id is not None:
            actor_name = admin_names.get(entry.actor_id)
        elif entry.actor_type == "coach" and entry.actor_id is not None:
            actor_name = coach_names.get(entry.actor_id)
        elif entry.actor_type == "system":
            actor_name = "系统"

        items.append(
            {
                "id": entry.id,
                "actor_type": entry.actor_type,
                "actor_id": entry.actor_id,
                "actor_name": actor_name,
                "action": entry.action,
                "target_type": entry.target_type,
                "target_id": entry.target_id,
                "detail": entry.detail,
                "ip": str(entry.ip) if entry.ip is not None else None,
                "at": _format_dt(entry.at),
            }
        )

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }
