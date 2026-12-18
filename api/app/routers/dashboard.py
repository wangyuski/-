"""Admin dashboard statistics and unqualified coach list endpoints (T-18, api.md §6)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import AdminAuth, get_app_settings, get_now, require_any_admin
from app.services.stats import (
    DashboardResponse,
    UnqualifiedListResponse,
    get_dashboard_stats,
    list_unqualified_coaches,
    validate_unqualified_filters,
)

router = APIRouter(tags=["dashboard"])


@router.get(
    "/api/admin/dashboard",
    response_model=DashboardResponse,
)
def get_admin_dashboard(
    course_id: int | None = Query(default=None),
    branch: str | None = Query(default=None),
    team: str | None = Query(default=None),
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> DashboardResponse:
    """Return R-08 scoped dashboard metrics strictly following api.md §6 '看板口径'."""
    return get_dashboard_stats(
        db,
        admin=auth.admin,
        course_id=course_id,
        branch=branch,
        team=team,
        now=now,
    )


@router.get(
    "/api/admin/unqualified",
    response_model=UnqualifiedListResponse,
)
def get_admin_unqualified(
    course_id: int = Query(...),
    branch: str | None = Query(default=None),
    team: str | None = Query(default=None),
    stage: str | None = Query(default=None),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> UnqualifiedListResponse:
    """List loginable required coaches who have not passed `course_id` (R-08, R-09)."""
    filters = validate_unqualified_filters(
        course_id=course_id,
        branch=branch,
        team=team,
        stage=stage,
        q=q,
    )
    return list_unqualified_coaches(
        db,
        admin=auth.admin,
        settings=settings,
        filters=filters,
        page=page,
        page_size=page_size,
    )
