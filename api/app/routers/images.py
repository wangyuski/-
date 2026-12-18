"""Admin image upload (content-sniffed & re-encoded) and /img/{filename} serving (T-11, api.md §5)."""

from __future__ import annotations

import io
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, UploadFile, status
from fastapi.responses import FileResponse
from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import Settings
from app.deps import AdminAuth, get_app_settings, require_admin
from app.errors import AppError, ErrorCode

logger = logging.getLogger(__name__)

router = APIRouter(tags=["images"])

MAX_IMAGE_FILE_BYTES = 5 * 1024 * 1024  # 5 MiB (api.md §5)
ALLOWED_IMAGE_FORMATS: tuple[str, ...] = ("JPEG", "PNG", "WEBP")
_FORMAT_TO_EXT: dict[str, str] = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
}
_EXT_TO_MEDIA_TYPE: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
_SAFE_IMAGE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_-]+\.(?:jpg|png|webp)$")


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Failed to unlink temp image file: %s", path, exc_info=True)


def _validate_and_reencode_image(raw_bytes: bytes) -> tuple[bytes, str]:
    """Detect real image type by content (JPEG/PNG/WEBP only), strip metadata, and re-encode.

    Explicitly rejects SVG, HTML, GIF, corrupt files, fake extensions, and decompression bombs.
    Returns (reencoded_bytes, extension_with_dot).
    """
    if not raw_bytes:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "图片文件不能为空",
            details={"fields": [{"field": "file", "reason": "图片文件不能为空"}]},
        )

    # First pass: strict format allowlist + Pillow structural verification
    try:
        with Image.open(io.BytesIO(raw_bytes), formats=list(ALLOWED_IMAGE_FORMATS)) as probe:
            detected_format = (probe.format or "").upper()
            if detected_format not in _FORMAT_TO_EXT:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "仅支持 jpg、png、webp 格式的图片",
                    details={"fields": [{"field": "file", "reason": "仅支持 jpg、png、webp 格式的图片"}]},
                )
            probe.verify()
    except AppError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "仅支持有效的 jpg、png、webp 图片文件（不支持 SVG 或损坏文件）",
            details={"fields": [{"field": "file", "reason": "图片格式不受支持或文件已损坏"}]},
        ) from exc

    # Second pass: decode full pixel data, normalize orientation, strip all EXIF/metadata, re-encode
    try:
        with Image.open(io.BytesIO(raw_bytes), formats=[detected_format]) as img:
            img.load()
            normalized = ImageOps.exif_transpose(img)
            out_buf = io.BytesIO()

            if detected_format == "JPEG":
                clean_img = normalized.convert("RGB") if normalized.mode != "RGB" else normalized
                clean_img.save(out_buf, format="JPEG", quality=85, optimize=True)
            elif detected_format == "PNG":
                if normalized.mode in ("RGB", "RGBA", "L", "LA"):
                    clean_img = normalized
                elif normalized.mode == "P" and "transparency" in normalized.info:
                    clean_img = normalized.convert("RGBA")
                else:
                    clean_img = normalized.convert("RGB")
                clean_img.save(out_buf, format="PNG", optimize=True)
            elif detected_format == "WEBP":
                if normalized.mode in ("RGB", "RGBA"):
                    clean_img = normalized
                elif "A" in normalized.getbands() or (
                    normalized.mode == "P" and "transparency" in normalized.info
                ):
                    clean_img = normalized.convert("RGBA")
                else:
                    clean_img = normalized.convert("RGB")
                clean_img.save(out_buf, format="WEBP", quality=85, method=4)
            else:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "仅支持 jpg、png、webp 格式的图片",
                )

            encoded_bytes = out_buf.getvalue()
    except AppError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "图片解码失败，请重新导出后上传",
            details={"fields": [{"field": "file", "reason": "图片解码失败"}]},
        ) from exc

    if not encoded_bytes:
        raise AppError(ErrorCode.VALIDATION_FAILED, "图片重新编码失败")

    return encoded_bytes, _FORMAT_TO_EXT[detected_format]


def _write_image_atomically(image_dir: Path, filename: str, payload: bytes) -> Path:
    """Write re-encoded image bytes via temp file + atomic replace (Windows-safe)."""
    image_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = image_dir / f".{filename}.{secrets.token_hex(8)}.tmp"
    final_path = image_dir / filename
    try:
        with tmp_path.open("wb") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(tmp_path, final_path)
    except BaseException:
        _safe_unlink(tmp_path)
        raise
    return final_path


@router.post("/api/admin/images", status_code=status.HTTP_201_CREATED)
async def upload_image(
    file: UploadFile = File(...),
    _auth: AdminAuth = Depends(require_admin),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Upload a single JPEG/PNG/WebP image (<= 5 MB), re-encode cleanly, and return /img/... URL."""
    try:
        raw_bytes = await file.read(MAX_IMAGE_FILE_BYTES + 1)
    finally:
        await file.close()

    if len(raw_bytes) > MAX_IMAGE_FILE_BYTES:
        raise AppError(
            ErrorCode.FILE_TOO_LARGE,
            "单张图片大小不能超过 5 MB",
            details={"max_bytes": MAX_IMAGE_FILE_BYTES},
        )

    encoded_bytes, ext = _validate_and_reencode_image(raw_bytes)
    filename = f"{secrets.token_hex(16)}{ext}"
    _write_image_atomically(settings.image_dir, filename, encoded_bytes)
    return {"url": f"/img/{filename}"}


@router.get("/img/{filename}")
def serve_image(
    filename: str,
    settings: Settings = Depends(get_app_settings),
) -> FileResponse:
    """Serve sanitized re-encoded images from IMAGE_DIR with nosniff header."""
    if not _SAFE_IMAGE_FILENAME_RE.match(filename):
        raise AppError(ErrorCode.NOT_FOUND, "图片不存在")

    image_root = settings.image_dir.resolve()
    candidate = (image_root / filename).resolve()
    if not candidate.is_relative_to(image_root) or not candidate.is_file():
        raise AppError(ErrorCode.NOT_FOUND, "图片不存在")

    media_type = _EXT_TO_MEDIA_TYPE.get(candidate.suffix.lower())
    if media_type is None:
        raise AppError(ErrorCode.NOT_FOUND, "图片不存在")

    return FileResponse(
        path=candidate,
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=86400",
        },
    )
