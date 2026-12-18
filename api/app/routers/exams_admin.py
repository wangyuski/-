"""Admin exam list, detail, and void endpoints (T-17, api.md §6-7, R-08, R-09, R-38, R-43)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel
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
from app.services.exam_void import (
    AdminExamDetailResponse,
    AdminExamListItem,
    AdminExamListResponse,
    get_admin_exam_detail,
    list_admin_exams,
    validate_exam_filters,
    void_exam,
)

router = APIRouter(tags=["exams-admin"])


class VoidExamRequest(BaseModel):
    reason: str


def _use_db_clock(request: Request) -> bool:
    return getattr(request.app.state, "clock", None) is None


@router.get(
    "/api/admin/exams",
    response_model=AdminExamListResponse,
)
def get_admin_exams(
    course_id: int | None = Query(default=None),
    branch: str | None = Query(default=None),
    team: str | None = Query(default=None),
    passed: bool | None = Query(default=None),
    submit_reason: str | None = Query(default=None),
    voided: bool | None = Query(default=None),
    include_voided: bool | None = Query(default=None),
    from_raw: str | None = Query(default=None, alias="from"),
    to_raw: str | None = Query(default=None, alias="to"),
    q: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AdminExamListResponse:
    """List submitted exams strictly filtered by the caller's R-08 scope."""
    filters = validate_exam_filters(
        course_id=course_id,
        branch=branch,
        team=team,
        passed=passed,
        submit_reason=submit_reason,
        voided=voided,
        include_voided=include_voided,
        from_raw=from_raw,
        to_raw=to_raw,
        q=q,
    )
    return list_admin_exams(
        db,
        admin=auth.admin,
        settings=settings,
        filters=filters,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/api/admin/exams/{exam_id}",
    response_model=AdminExamDetailResponse,
)
def get_admin_exam(
    exam_id: int,
    request: Request,
    response: Response,
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    now: datetime = Depends(get_now),
) -> AdminExamDetailResponse:
    """Fetch full exam detail (always includes answers/analysis + screen-switch events, R-08 scoped)."""
    detail = get_admin_exam_detail(
        db,
        admin=auth.admin,
        settings=settings,
        exam_id=exam_id,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
    response.headers["Cache-Control"] = "no-store"
    return detail


@router.post(
    "/api/admin/exams/{exam_id}/void",
    response_model=AdminExamListItem,
)
def post_void_exam(
    exam_id: int,
    payload: VoidExamRequest,
    request: Request,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> AdminExamListItem:
    """Void the latest submitted non-voided exam for a coach/course (admin only, R-38)."""
    return void_exam(
        db,
        admin=auth.admin,
        settings=settings,
        exam_id=exam_id,
        reason=payload.reason,
        client_ip=client_ip,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
