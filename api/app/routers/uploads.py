"""Admin endpoints for chunked video uploads and completion (R-13, R-14, R-17; api.md §5)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import AdminAuth, get_app_settings, get_client_ip, get_now, require_admin
from app.errors import AppError, ErrorCode
from app.models import Upload
from app.services.uploads import (
    complete_upload,
    create_upload,
    expected_chunk_count,
    list_received_chunks,
    store_upload_chunk,
)

router = APIRouter(tags=["uploads"])


class UploadCreateRequest(BaseModel):
    course_id: StrictInt = Field(ge=1)
    category_id: StrictInt = Field(ge=1)
    title: str = Field(min_length=1, max_length=200)
    filename: str = Field(min_length=1, max_length=500)
    size_bytes: StrictInt = Field(ge=1)


def _parse_content_length(request: Request) -> int | None:
    raw = request.headers.get("content-length")
    if not raw:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


@router.post("/api/admin/uploads", status_code=status.HTTP_201_CREATED)
def create_upload_task(
    payload: UploadCreateRequest,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Create a new chunked video upload task after validating course/category and disk space."""
    upload = create_upload(
        db,
        settings=settings,
        admin_id=auth.admin.id,
        course_id=payload.course_id,
        category_id=payload.category_id,
        title=payload.title,
        filename=payload.filename,
        size_bytes=payload.size_bytes,
        now=now,
    )
    return {
        "id": str(upload.id),
        "chunk_size": upload.chunk_size,
        "received": [],
    }


@router.get("/api/admin/uploads/{upload_id}")
def get_upload_task(
    upload_id: uuid.UUID,
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Inspect upload status and received chunk list (derived directly from disk)."""
    upload = db.scalar(select(Upload).where(Upload.id == upload_id))
    if upload is None:
        raise AppError(ErrorCode.NOT_FOUND, "上传任务不存在")

    total_chunks = expected_chunk_count(upload.size_bytes, upload.chunk_size)
    received = list_received_chunks(settings.upload_dir, upload.id, total_chunks)
    return {
        "id": str(upload.id),
        "status": upload.status,
        "chunk_size": upload.chunk_size,
        "received": received,
        "material_id": upload.material_id,
        "reject_code": upload.reject_code,
    }


@router.put("/api/admin/uploads/{upload_id}/chunks/{n}")
async def upload_chunk(
    upload_id: uuid.UUID,
    n: int,
    request: Request,
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Stream a single binary chunk to disk via temp file + atomic rename."""
    upload = db.scalar(select(Upload).where(Upload.id == upload_id))
    if upload is None:
        raise AppError(ErrorCode.NOT_FOUND, "上传任务不存在")

    received_count = await store_upload_chunk(
        settings.upload_dir,
        upload=upload,
        chunk_index=n,
        stream=request.stream(),
        content_length=_parse_content_length(request),
    )
    return {"received_count": received_count}


@router.post("/api/admin/uploads/{upload_id}/complete")
def complete_upload_task(
    upload_id: uuid.UUID,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Verify chunks, merge, validate video via ffprobe, and enqueue transcoding (idempotent)."""
    material_id, duration_sec = complete_upload(
        db,
        settings=settings,
        upload_id=upload_id,
        admin_id=auth.admin.id,
        client_ip=client_ip,
        now=now,
    )
    return {
        "material_id": material_id,
        "duration_sec": duration_sec,
    }
