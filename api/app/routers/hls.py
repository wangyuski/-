"""HLS AES-128 key delivery (R-19), admin video preview (R-18), and dev-only /hls serving."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import (
    AdminAuth,
    get_app_settings,
    get_client_ip,
    get_now,
    require_admin,
    validate_admin_session,
)
from app.errors import AppError, ErrorCode
from app.models import Course, Material
from app.services.auth import ADMIN_COOKIE_NAME, COACH_COOKIE_NAME, validate_coach_session
from app.services.course_rules import coach_matches_course_targets
from app.services.crypto import decrypt_bytes
from app.services.media import (
    HLS_KEY_LENGTH_BYTES,
    HLS_RENDITIONS,
    build_hls_url,
    resolve_hls_quality,
)

router = APIRouter(tags=["hls"])

_PREVIEWABLE_VIDEO_STATUSES = frozenset({"ready", "published", "archived"})
_DEV_HLS_MEDIA_TYPES: dict[str, str] = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
}


def _decrypt_hls_key(material: Material, settings: Settings) -> bytes:
    if material.hls_key_enc is None:
        raise AppError(ErrorCode.NOT_FOUND, "视频密钥不存在")
    try:
        key_bytes = decrypt_bytes(material.hls_key_enc, settings.data_enc_key_bytes)
    except ValueError as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, "无法解密视频密钥") from exc
    if len(key_bytes) != HLS_KEY_LENGTH_BYTES:
        raise AppError(ErrorCode.INTERNAL_ERROR, "视频密钥长度异常")
    return key_bytes


@router.get("/api/hls/keys/{material_id}")
def get_hls_key(
    material_id: int,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    now: datetime = Depends(get_now),
) -> Response:
    """Return the 16-byte AES-128 key for an authorized admin or required coach (R-19)."""
    admin_token = request.cookies.get(ADMIN_COOKIE_NAME)
    coach_token = request.cookies.get(COACH_COOKIE_NAME)

    admin_auth_error: AppError | None = None
    non_admin_backend_logged_in = False

    # 1. Try admin session first (allows top-level admin to preview ready/published/archived videos)
    if admin_token:
        try:
            admin, _, _ = validate_admin_session(db, token=admin_token, now=now)
            if admin.must_change_password:
                admin_auth_error = AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED)
            elif admin.role == "admin":
                material = db.scalar(
                    select(Material).where(
                        Material.id == material_id,
                        Material.type == "video",
                        Material.hls_key_enc.is_not(None),
                    )
                )
                if material is None:
                    raise AppError(ErrorCode.NOT_FOUND, "资料不存在")
                key_bytes = _decrypt_hls_key(material, settings)
                return Response(
                    content=key_bytes,
                    media_type="application/octet-stream",
                    headers={
                        "Cache-Control": "no-store",
                        "Pragma": "no-cache",
                    },
                )
            else:
                non_admin_backend_logged_in = True
        except AppError as exc:
            if exc.code == ErrorCode.NOT_FOUND.value or exc.code == ErrorCode.INTERNAL_ERROR.value:
                raise
            admin_auth_error = exc

    # 2. Try coach session (requires PIN changed, published course & material, and R-12 target match)
    if coach_token:
        coach, _, _ = validate_coach_session(db, token=coach_token, now=now)
        if coach.pin_must_change:
            raise AppError(ErrorCode.PIN_CHANGE_REQUIRED)

        material = db.scalar(
            select(Material)
            .join(Course, Course.id == Material.course_id)
            .where(
                Material.id == material_id,
                Material.type == "video",
                Material.status == "published",
                Material.hls_key_enc.is_not(None),
                Course.published.is_(True),
                coach_matches_course_targets(
                    Course.id,
                    branch_expr=coach.branch,
                    team_expr=coach.team,
                    board_expr=coach.board,
                ),
            )
        )
        if material is None:
            raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

        key_bytes = _decrypt_hls_key(material, settings)
        return Response(
            content=key_bytes,
            media_type="application/octet-stream",
            headers={
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
            },
        )

    # 3. Authenticated as branch_head / team_lead (not top-level admin, no coach session) -> 404
    if non_admin_backend_logged_in:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    if admin_auth_error is not None:
        raise admin_auth_error

    raise AppError(ErrorCode.AUTH_REQUIRED)


@router.get("/api/admin/materials/{material_id}/preview")
def admin_preview_material(
    material_id: int,
    quality: str | None = Query(default=None),
    _auth: AdminAuth = Depends(require_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
) -> dict[str, object]:
    """Return HLS preview URL for a transcoded video material (R-18, api.md §5)."""
    selected_quality = resolve_hls_quality(
        client_ip=client_ip,
        lan_cidrs=settings.lan_cidrs,
        requested_quality=quality,
    )

    material = db.scalar(select(Material).where(Material.id == material_id))
    if material is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    if (
        material.type != "video"
        or material.status not in _PREVIEWABLE_VIDEO_STATUSES
        or not material.hls_dir
        or material.hls_key_enc is None
    ):
        raise AppError(ErrorCode.INVALID_STATE, "当前资料状态不支持视频预览")

    return {
        "hls_url": build_hls_url(material.hls_dir, selected_quality),
        "quality": selected_quality,
        "available_qualities": list(HLS_RENDITIONS),
    }


@router.get("/hls/{file_path:path}")
def serve_dev_hls_asset(
    file_path: str,
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    """Dev-only read-only HLS asset endpoint (.m3u8 and .ts only); production IIS serves /hls directly."""
    if settings.app_env != "dev":
        raise AppError(ErrorCode.NOT_FOUND, "资源不存在")

    parts = Path(file_path).parts
    if not parts or any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        raise AppError(ErrorCode.NOT_FOUND, "资源不存在")

    hls_root = settings.hls_dir.resolve()
    candidate = (hls_root / file_path).resolve()
    if not candidate.is_relative_to(hls_root):
        raise AppError(ErrorCode.NOT_FOUND, "资源不存在")

    suffix = candidate.suffix.lower()
    media_type = _DEV_HLS_MEDIA_TYPES.get(suffix)
    if media_type is None or not candidate.is_file():
        raise AppError(ErrorCode.NOT_FOUND, "资源不存在")

    cache_control = "no-cache" if suffix == ".m3u8" else "public, max-age=3600"
    return FileResponse(
        path=candidate,
        media_type=media_type,
        headers={"Cache-Control": cache_control},
    )
