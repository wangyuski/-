"""Import preview, inspection, and transactional commit endpoints (admin role only; api.md §6-7)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, File, UploadFile, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import AdminAuth, get_app_settings, get_client_ip, get_now, require_admin
from app.errors import AppError, ErrorCode
from app.models import ImportBatch
from app.services.roster import (
    IMPORT_BATCH_TTL,
    MAX_ROSTER_FILE_BYTES,
    commit_roster_batch,
    create_roster_preview_batch,
)

router = APIRouter(tags=["imports"])


class ImportCommitRequest(BaseModel):
    mode: str = "update"
    include_test_rows: bool = False


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _ensure_utc(dt).isoformat().replace("+00:00", "Z")


def _is_batch_expired(batch: ImportBatch, now: datetime) -> bool:
    return (_ensure_utc(now) - _ensure_utc(batch.created_at)) >= IMPORT_BATCH_TTL


@router.post("/api/admin/imports/roster", status_code=status.HTTP_201_CREATED)
async def preview_roster_import(
    file: UploadFile = File(...),
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Upload a roster .xlsx file, run precheck, and persist encrypted preview batch."""
    try:
        # Read at most MAX_ROSTER_FILE_BYTES + 1 bytes to guard memory on oversized uploads
        file_bytes = await file.read(MAX_ROSTER_FILE_BYTES + 1)
    finally:
        await file.close()

    if len(file_bytes) > MAX_ROSTER_FILE_BYTES:
        raise AppError(ErrorCode.FILE_TOO_LARGE, "花名册文件不能超过 10 MB")

    batch = create_roster_preview_batch(
        db,
        settings=settings,
        admin_id=auth.admin.id,
        filename=file.filename,
        file_bytes=file_bytes,
        now=now,
    )
    return {
        "id": str(batch.id),
        "report": batch.report,
    }


@router.get("/api/admin/imports/{batch_id}")
def get_import_batch(
    batch_id: uuid.UUID,
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    """Inspect a previously uploaded import batch and its precheck report."""
    batch = db.scalar(select(ImportBatch).where(ImportBatch.id == batch_id))
    if batch is None:
        raise AppError(ErrorCode.NOT_FOUND, "导入批次不存在")

    if batch.status == "previewed" and _is_batch_expired(batch, now):
        locked = db.scalar(
            select(ImportBatch)
            .where(ImportBatch.id == batch_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is not None and locked.status == "previewed" and _is_batch_expired(locked, now):
            locked.status = "expired"
            locked.payload_enc = None
            db.commit()
            db.refresh(locked)
            batch = locked

    return {
        "id": str(batch.id),
        "kind": batch.kind,
        "filename": batch.filename,
        "status": batch.status,
        "report": batch.report,
        "created_at": _format_dt(batch.created_at),
        "committed_at": _format_dt(batch.committed_at),
    }


@router.post("/api/admin/imports/{batch_id}/commit")
def commit_import_batch(
    batch_id: uuid.UUID,
    payload: ImportCommitRequest | None = None,
    auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, int]:
    """Commit a previewed import batch atomically and clear its encrypted raw payload."""
    body = payload if payload is not None else ImportCommitRequest()

    batch = db.scalar(
        select(ImportBatch)
        .where(ImportBatch.id == batch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if batch is None:
        raise AppError(ErrorCode.NOT_FOUND, "导入批次不存在")

    if batch.status == "committed":
        raise AppError(ErrorCode.INVALID_STATE, "该导入批次已提交，请勿重复提交")

    if batch.status == "expired":
        raise AppError(ErrorCode.INVALID_STATE, "该导入批次已过期，请重新上传预检")

    if _is_batch_expired(batch, now):
        batch.status = "expired"
        batch.payload_enc = None
        db.commit()
        raise AppError(ErrorCode.INVALID_STATE, "该导入批次已超过 24 小时过期，请重新上传预检")

    blocking = batch.report.get("blocking") if isinstance(batch.report, dict) else None
    if blocking:
        raise AppError(
            ErrorCode.IMPORT_BLOCKED,
            "预检存在阻断错误，无法提交",
            details={"blocking_count": len(blocking)},
        )

    if batch.kind == "roster":
        return commit_roster_batch(
            db,
            settings=settings,
            batch=batch,
            mode=body.mode.strip(),
            include_test_rows=body.include_test_rows,
            admin_id=auth.admin.id,
            client_ip=client_ip,
            now=now,
        )

    raise AppError(ErrorCode.INVALID_STATE, "暂不支持提交该类型的导入批次")
