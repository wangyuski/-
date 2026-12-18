"""Global application settings endpoints (admin only; R-40, R-45, D-02, api.md §5 & §7)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import AdminAuth, get_client_ip, get_now, require_admin
from app.errors import AppError, ErrorCode
from app.models import Course
from app.services.audit import write_audit
from app.services.course_rules import get_or_create_app_settings, publish_blockers

router = APIRouter(tags=["admin_settings"])


class SettingsUpdateRequest(BaseModel):
    default_pass_pct: StrictInt | None = Field(..., ge=1, le=100)


@router.get("/api/admin/settings")
def get_admin_settings(
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, int | None]:
    setting = get_or_create_app_settings(db)
    return {"default_pass_pct": setting.default_pass_pct}


@router.put("/api/admin/settings")
def update_admin_settings(
    payload: SettingsUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, int | None]:
    # Canonical lock order: app_settings (FOR UPDATE) -> courses (ORDER BY id ASC)
    setting = get_or_create_app_settings(db, lock_mode="update")
    before_pct = setting.default_pass_pct
    new_pct = payload.default_pass_pct

    setting.default_pass_pct = new_pct
    setting.updated_at = now
    setting.updated_by = auth.admin.id
    db.flush()

    # Check every published course via the single canonical publish_blockers(db, course_id)
    published_courses = db.scalars(
        select(Course)
        .where(Course.published.is_(True))
        .order_by(Course.id.asc())
        .with_for_update(read=True)
    ).all()

    violated_reasons: list[str] = []
    for course in published_courses:
        for reason in publish_blockers(db, course.id):
            if reason not in violated_reasons:
                violated_reasons.append(reason)

    if violated_reasons:
        db.rollback()
        raise AppError(
            ErrorCode.COURSE_RULE_VIOLATED,
            "清空全局及格线会导致已发布课程缺少有效及格线",
            details={"reasons": violated_reasons},
        )

    changes: dict[str, dict[str, Any]] = {}
    if before_pct != new_pct:
        changes["default_pass_pct"] = {"before": before_pct, "after": new_pct}

    write_audit(
        db,
        actor_type="admin",
        actor_id=auth.admin.id,
        action="settings.update",
        target_type="app_settings",
        target_id="default",
        detail={
            "name": "全局设置",
            "changes": changes,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(setting)
    return {"default_pass_pct": setting.default_pass_pct}
