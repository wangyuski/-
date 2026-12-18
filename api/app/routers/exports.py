"""Admin Excel (.xlsx) export endpoints (T-18, R-08, R-09, api.md §6-7)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import (
    AdminAuth,
    get_app_settings,
    get_client_ip,
    get_now,
    require_any_admin,
)
from app.services.exam_void import validate_exam_filters
from app.services.export import (
    build_xlsx_response,
    export_coaches_xlsx,
    export_exams_xlsx,
    export_unqualified_xlsx,
)
from app.services.stats import validate_coach_filters, validate_unqualified_filters

router = APIRouter(tags=["exports"])


@router.get("/api/admin/export/coaches.xlsx")
def download_coaches_xlsx(
    branch: str | None = Query(default=None),
    team: str | None = Query(default=None),
    board: str | None = Query(default=None),
    status: str | None = Query(default=None),
    login_state: str | None = Query(default=None),
    q: str | None = Query(default=None),
    full_phone: bool = Query(default=False),
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> Response:
    """Export filtered, R-08 scoped coach list as .xlsx; full_phone=true requires admin (R-09)."""
    filters = validate_coach_filters(
        branch=branch,
        team=team,
        board=board,
        status=status,
        login_state=login_state,
        q=q,
    )
    xlsx_bytes, filename = export_coaches_xlsx(
        db,
        settings=settings,
        admin=auth.admin,
        filters=filters,
        full_phone=full_phone,
        client_ip=client_ip,
        now=now,
    )
    return build_xlsx_response(
        xlsx_bytes,
        filename=filename,
        ascii_fallback="coaches.xlsx",
    )


@router.get("/api/admin/export/exams.xlsx")
def download_exams_xlsx(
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
    full_phone: bool = Query(default=False),
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> Response:
    """Export filtered, R-08 scoped exams list as .xlsx; full_phone=true requires admin (R-09)."""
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
    xlsx_bytes, filename = export_exams_xlsx(
        db,
        settings=settings,
        admin=auth.admin,
        filters=filters,
        full_phone=full_phone,
        client_ip=client_ip,
        now=now,
    )
    return build_xlsx_response(
        xlsx_bytes,
        filename=filename,
        ascii_fallback="exams.xlsx",
    )


@router.get("/api/admin/export/unqualified.xlsx")
def download_unqualified_xlsx(
    course_id: int = Query(...),
    branch: str | None = Query(default=None),
    team: str | None = Query(default=None),
    stage: str | None = Query(default=None),
    q: str | None = Query(default=None),
    full_phone: bool = Query(default=False),
    auth: AdminAuth = Depends(require_any_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> Response:
    """Export R-08 scoped unqualified coaches as .xlsx; full_phone=true requires admin (R-09)."""
    filters = validate_unqualified_filters(
        course_id=course_id,
        branch=branch,
        team=team,
        stage=stage,
        q=q,
    )
    xlsx_bytes, filename = export_unqualified_xlsx(
        db,
        settings=settings,
        admin=auth.admin,
        filters=filters,
        full_phone=full_phone,
        client_ip=client_ip,
        now=now,
    )
    return build_xlsx_response(
        xlsx_bytes,
        filename=filename,
        ascii_fallback="unqualified.xlsx",
    )
