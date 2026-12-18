"""Admin endpoints for materials management: list, create doc, update, publish, archive, retry.

Implements R-13, R-16, R-20, R-45, states.md §3, and api.md §5 & §7 (admin role only).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import AdminAuth, get_app_settings, get_client_ip, get_now, require_admin
from app.services.materials import (
    archive_material,
    create_doc_material,
    get_material,
    list_materials,
    publish_material,
    retry_material,
    update_material,
)

router = APIRouter(tags=["materials_admin"])


class DocMaterialCreateRequest(BaseModel):
    course_id: StrictInt = Field(ge=1)
    category_id: StrictInt = Field(ge=1)
    title: str = Field(min_length=1, max_length=200)
    body_html: str
    min_stay_sec: StrictInt = Field(default=30, ge=0)
    sort: StrictInt = 0


class MaterialUpdateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    sort: StrictInt | None = None
    category_id: StrictInt | None = Field(default=None, ge=1)
    required_pct: StrictInt | None = Field(default=None, ge=1, le=100)
    min_stay_sec: StrictInt | None = Field(default=None, ge=0)
    body_html: str | None = None


@router.get("/api/admin/materials")
def admin_list_materials(
    course_id: int | None = Query(default=None, ge=1),
    category_id: int | None = Query(default=None, ge=1),
    status_filter: str | None = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List materials with optional filtering by course_id, category_id, and status."""
    return list_materials(
        db,
        course_id=course_id,
        category_id=category_id,
        status_filter=status_filter,
        page=page,
        page_size=page_size,
    )


@router.get("/api/admin/materials/{material_id}")
def admin_get_material(
    material_id: int,
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Fetch a single material by ID."""
    return get_material(db, material_id)


@router.post("/api/admin/materials", status_code=status.HTTP_201_CREATED)
def admin_create_doc_material(
    payload: DocMaterialCreateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Create a new doc material with whitelist-sanitized HTML in status='ready'."""
    return create_doc_material(
        db,
        admin_id=auth.admin.id,
        course_id=payload.course_id,
        category_id=payload.category_id,
        title=payload.title,
        body_html=payload.body_html,
        min_stay_sec=payload.min_stay_sec,
        sort=payload.sort,
        client_ip=client_ip,
        now=now,
    )


@router.patch("/api/admin/materials/{material_id}")
def admin_update_material(
    material_id: int,
    payload: MaterialUpdateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Update material metadata or doc body_html; category changes enforce R-45."""
    return update_material(
        db,
        material_id=material_id,
        admin_id=auth.admin.id,
        fields_set=set(payload.model_fields_set),
        title=payload.title,
        sort=payload.sort,
        category_id=payload.category_id,
        required_pct=payload.required_pct,
        min_stay_sec=payload.min_stay_sec,
        body_html=payload.body_html,
        client_ip=client_ip,
        now=now,
    )


@router.post("/api/admin/materials/{material_id}/publish")
def admin_publish_material(
    material_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Publish a ready/archived material (for videos, verifies HLS and deletes original post-commit)."""
    return publish_material(
        db,
        settings=settings,
        material_id=material_id,
        admin_id=auth.admin.id,
        client_ip=client_ip,
        now=now,
    )


@router.post("/api/admin/materials/{material_id}/archive")
def admin_archive_material(
    material_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Archive a published material after verifying R-45 publish_blockers."""
    return archive_material(
        db,
        material_id=material_id,
        admin_id=auth.admin.id,
        client_ip=client_ip,
        now=now,
    )


@router.post("/api/admin/materials/{material_id}/retry")
def admin_retry_material(
    material_id: int,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Retry a failed video material transcode (failed -> queued + new TranscodeJob)."""
    return retry_material(
        db,
        material_id=material_id,
        admin_id=auth.admin.id,
        client_ip=client_ip,
        now=now,
    )
