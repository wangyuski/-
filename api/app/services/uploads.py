"""Chunked video upload service, disk-space guard (R-17), merge/probe pipeline (R-14), and 48h cleanup."""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, load_settings
from app.db import create_db_engine, create_session_factory
from app.errors import AppError, ErrorCode
from app.models import Course, CourseCategory, Material, TranscodeJob, Upload
from app.services.audit import write_audit
from app.services.media import MAX_VIDEO_DURATION_SEC, probe_video

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE = 10 * 1024 * 1024  # 10 MiB (matches uploads.chunk_size default 10485760)
MAX_UPLOAD_SIZE_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB (api.md §5)
UPLOAD_EXPIRE_TTL = timedelta(hours=48)
MERGE_BUFFER_SIZE = 1024 * 1024  # 1 MiB streaming copy buffer

_PART_FILENAME_RE = re.compile(r"^(0|[1-9]\d*)\.part$")
_DURATION_QUANT = Decimal("0.001")


@dataclass(frozen=True)
class CleanupResult:
    """Summary returned by cleanup_expired_uploads."""

    expired_upload_ids: tuple[uuid.UUID, ...]
    removed_dirs: int
    orphan_dirs_removed: int


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_unlink(path: Path) -> None:
    """Best-effort file deletion after handles have been explicitly closed."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Failed to unlink file: %s", path, exc_info=True)


def _safe_rmtree(path: Path) -> bool:
    """Remove a directory tree if it exists; return True if removed."""
    if not path.exists():
        return False
    try:
        shutil.rmtree(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("Failed to remove directory: %s", path, exc_info=True)
        return False


def get_free_bytes(path: Path) -> int:
    """Return free disk bytes on the volume containing path (patchable in unit tests)."""
    path.mkdir(parents=True, exist_ok=True)
    return int(shutil.disk_usage(path).free)


def check_disk_space(upload_dir: Path, size_bytes: int, min_free_gb: int) -> None:
    """Enforce R-17: free_bytes - 2 * size_bytes > min_free_gb * 1 GiB."""
    free_bytes = get_free_bytes(upload_dir)
    min_free_bytes = min_free_gb * 1024 * 1024 * 1024
    if free_bytes - 2 * size_bytes <= min_free_bytes:
        raise AppError(
            ErrorCode.STORAGE_LOW,
            f"磁盘剩余空间不足，需保证减去 2 倍文件大小后仍大于 {min_free_gb} GB",
        )


def upload_tmp_dir(upload_dir: Path, upload_id: uuid.UUID) -> Path:
    """Server-generated temp chunk directory: UPLOAD_DIR/tmp/{upload_id}."""
    return upload_dir / "tmp" / str(upload_id)


def original_relative_path(course_id: int, upload_id: uuid.UUID) -> str:
    """Relative POSIX path stored in materials.source_path."""
    return f"originals/{course_id}/{upload_id}.mp4"


def original_file_path(upload_dir: Path, course_id: int, upload_id: uuid.UUID) -> Path:
    """Absolute merged video path: UPLOAD_DIR/originals/{course_id}/{upload_id}.mp4."""
    return upload_dir / "originals" / str(course_id) / f"{upload_id}.mp4"


def resolve_source_path(upload_dir: Path, source_path: str) -> Path:
    """Resolve materials.source_path against UPLOAD_DIR (supports relative or absolute paths)."""
    candidate = Path(source_path)
    if candidate.is_absolute():
        return candidate
    return upload_dir / candidate


def expected_chunk_count(size_bytes: int, chunk_size: int) -> int:
    """Return the exact number of chunks expected for size_bytes and chunk_size."""
    if size_bytes <= 0 or chunk_size <= 0:
        raise ValueError("size_bytes and chunk_size must be positive")
    return (size_bytes + chunk_size - 1) // chunk_size


def expected_chunk_size(size_bytes: int, chunk_size: int, chunk_index: int) -> int:
    """Return the exact expected byte length of chunk_index (0-based)."""
    total = expected_chunk_count(size_bytes, chunk_size)
    if chunk_index < 0 or chunk_index >= total:
        raise ValueError("chunk_index out of range")
    if chunk_index < total - 1:
        return chunk_size
    return size_bytes - (total - 1) * chunk_size


def list_received_chunks(upload_dir: Path, upload_id: uuid.UUID, total_chunks: int) -> list[int]:
    """Derive received chunk indices directly from disk (*.part files)."""
    tmp_dir = upload_tmp_dir(upload_dir, upload_id)
    if not tmp_dir.is_dir():
        return []

    indices: list[int] = []
    try:
        entries = list(tmp_dir.iterdir())
    except OSError:
        return []

    for entry in entries:
        match = _PART_FILENAME_RE.match(entry.name)
        if not match or not entry.is_file():
            continue
        idx = int(match.group(1))
        if 0 <= idx < total_chunks:
            indices.append(idx)

    indices.sort()
    return indices


def _validate_mp4_filename(raw_filename: str) -> str:
    clean = raw_filename.strip()
    if not clean:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "文件名不能为空",
            details={"fields": [{"field": "filename", "reason": "文件名不能为空"}]},
        )
    # Extract basename across both POSIX and Windows separators solely to validate extension;
    # client filename is NEVER used when constructing filesystem paths.
    base = clean.replace("\\", "/").rsplit("/", 1)[-1]
    if not base.lower().endswith(".mp4") or len(base) <= 4:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "只支持上传 mp4 格式视频",
            details={"fields": [{"field": "filename", "reason": "只支持上传 mp4 格式视频"}]},
        )
    return clean


def create_upload(
    db: Session,
    *,
    settings: Settings,
    admin_id: int,
    course_id: int,
    category_id: int,
    title: str,
    filename: str,
    size_bytes: int,
    now: datetime,
) -> Upload:
    """Validate upload metadata, check disk space (R-17), and persist a new upload task."""
    clean_title = title.strip()
    if not clean_title:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "资料标题不能为空",
            details={"fields": [{"field": "title", "reason": "资料标题不能为空"}]},
        )

    clean_filename = _validate_mp4_filename(filename)

    if size_bytes <= 0:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "文件大小必须大于 0",
            details={"fields": [{"field": "size_bytes", "reason": "文件大小必须大于 0"}]},
        )

    if size_bytes > MAX_UPLOAD_SIZE_BYTES:
        raise AppError(
            ErrorCode.FILE_TOO_LARGE,
            "单个视频文件大小不能超过 8 GB",
            details={"max_bytes": MAX_UPLOAD_SIZE_BYTES},
        )

    course = db.scalar(select(Course).where(Course.id == course_id))
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    category = db.scalar(select(CourseCategory).where(CourseCategory.id == category_id))
    if category is None:
        raise AppError(ErrorCode.NOT_FOUND, "类别不存在")
    if category.course_id != course.id:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "所选类别不属于该课程",
            details={"fields": [{"field": "category_id", "reason": "所选类别不属于该课程"}]},
        )
    # R-13: Deactivated category cannot be selected for new material
    if not category.active:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "该类别已停用，不能用于新建资料",
            details={"fields": [{"field": "category_id", "reason": "该类别已停用，不能用于新建资料"}]},
        )

    # R-17: Check remaining free space on upload volume
    check_disk_space(settings.upload_dir, size_bytes, settings.min_free_gb)

    upload = Upload(
        course_id=course.id,
        category_id=category.id,
        title=clean_title,
        filename=clean_filename,
        size_bytes=size_bytes,
        chunk_size=DEFAULT_CHUNK_SIZE,
        status="uploading",
        reject_code=None,
        material_id=None,
        created_by=admin_id,
        created_at=now,
        updated_at=now,
    )
    db.add(upload)
    db.commit()
    db.refresh(upload)
    return upload


async def store_upload_chunk(
    upload_dir: Path,
    *,
    upload: Upload,
    chunk_index: int,
    stream: AsyncIterator[bytes],
    content_length: int | None = None,
) -> int:
    """Stream a single chunk directly to a temporary file and atomically rename to {n}.part.

    Never buffers the entire file or chunk in memory. Returns the current received chunk count
    derived from disk.
    """
    if upload.status != "uploading":
        raise AppError(ErrorCode.INVALID_STATE, "当前上传任务状态不允许上传分片")

    total_chunks = expected_chunk_count(upload.size_bytes, upload.chunk_size)
    if chunk_index < 0 or chunk_index >= total_chunks:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"分片序号超出范围（有效范围 0..{total_chunks - 1}）",
            details={"fields": [{"field": "n", "reason": "分片序号超出范围"}]},
        )

    expected_len = expected_chunk_size(upload.size_bytes, upload.chunk_size, chunk_index)

    if content_length is not None and content_length > expected_len:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"分片大小不符，期望 {expected_len} 字节",
            details={"expected_bytes": expected_len, "actual_bytes": content_length},
        )

    tmp_dir = upload_tmp_dir(upload_dir, upload.id)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = tmp_dir / f"{chunk_index}.part.tmp.{uuid.uuid4().hex}"
    final_file = tmp_dir / f"{chunk_index}.part"

    written = 0
    size_exceeded = False
    try:
        with tmp_file.open("wb") as handle:
            async for piece in stream:
                if not piece:
                    continue
                if written + len(piece) > expected_len:
                    size_exceeded = True
                    break
                handle.write(piece)
                written += len(piece)
            handle.flush()
    except BaseException:
        _safe_unlink(tmp_file)
        raise

    if size_exceeded or written != expected_len:
        _safe_unlink(tmp_file)
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"分片大小不符，期望 {expected_len} 字节",
            details={"expected_bytes": expected_len, "actual_bytes": written},
        )

    try:
        os.replace(tmp_file, final_file)
    except OSError as exc:
        _safe_unlink(tmp_file)
        raise AppError(ErrorCode.INVALID_STATE, "上传任务状态已变更，无法保存分片") from exc

    return len(list_received_chunks(upload_dir, upload.id, total_chunks))


def _verify_chunks_on_disk(
    tmp_dir: Path,
    *,
    size_bytes: int,
    chunk_size: int,
) -> tuple[int, list[int], list[int]]:
    """Verify all expected chunks exist on disk with exact sizes and matching total byte sum."""
    total_chunks = expected_chunk_count(size_bytes, chunk_size)
    missing: list[int] = []
    size_mismatched: list[int] = []
    total_actual_bytes = 0

    for idx in range(total_chunks):
        part_path = tmp_dir / f"{idx}.part"
        if not part_path.is_file():
            missing.append(idx)
            continue
        actual_size = part_path.stat().st_size
        exp_size = expected_chunk_size(size_bytes, chunk_size, idx)
        if actual_size != exp_size:
            size_mismatched.append(idx)
        total_actual_bytes += actual_size

    return total_actual_bytes, missing, size_mismatched


def _merge_chunks_streaming(
    tmp_dir: Path,
    dest_path: Path,
    *,
    total_chunks: int,
) -> None:
    """Merge chunks sequentially in streaming buffers, deleting each .part right after copying."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with dest_path.open("wb") as dst:
            for idx in range(total_chunks):
                part_path = tmp_dir / f"{idx}.part"
                with part_path.open("rb") as src:
                    shutil.copyfileobj(src, dst, length=MERGE_BUFFER_SIZE)
                # File handle `src` is now closed (Windows-safe); unlink immediately to avoid 2x disk usage
                part_path.unlink()
            dst.flush()
    except BaseException:
        _safe_unlink(dest_path)
        raise


def complete_upload(
    db: Session,
    *,
    settings: Settings,
    upload_id: uuid.UUID,
    admin_id: int,
    client_ip: str | None,
    now: datetime,
) -> tuple[int, float]:
    """Verify chunks, merge, ffprobe-validate (R-14), and atomically create Material + TranscodeJob.

    Idempotent when called again on an already-completed upload.
    """
    upload = db.scalar(
        select(Upload)
        .where(Upload.id == upload_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if upload is None:
        raise AppError(ErrorCode.NOT_FOUND, "上传任务不存在")

    # Idempotent completion: return the existing material without re-queuing
    if upload.status == "completed" and upload.material_id is not None:
        material = db.scalar(select(Material).where(Material.id == upload.material_id))
        if material is None or material.duration_sec is None:
            raise AppError(ErrorCode.INVALID_STATE, "已完成上传关联的资料不存在")
        return material.id, float(material.duration_sec)

    if upload.status != "uploading":
        raise AppError(ErrorCode.INVALID_STATE, "当前上传任务状态不允许完成操作")

    tmp_dir = upload_tmp_dir(settings.upload_dir, upload.id)
    total_chunks = expected_chunk_count(upload.size_bytes, upload.chunk_size)
    total_actual_bytes, missing, size_mismatched = _verify_chunks_on_disk(
        tmp_dir,
        size_bytes=upload.size_bytes,
        chunk_size=upload.chunk_size,
    )

    if missing:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"尚有 {len(missing)} 个分片未上传，无法合并",
            details={"missing_chunks": missing},
        )
    if size_mismatched or total_actual_bytes != upload.size_bytes:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "分片大小或总大小与声明不一致，请重新上传异常分片",
            details={
                "invalid_chunks": size_mismatched,
                "expected_size_bytes": upload.size_bytes,
                "actual_size_bytes": total_actual_bytes,
            },
        )

    category = db.scalar(
        select(CourseCategory).where(
            CourseCategory.id == upload.category_id,
            CourseCategory.course_id == upload.course_id,
        )
    )
    if category is None:
        raise AppError(ErrorCode.NOT_FOUND, "类别不存在")
    if not category.active:
        raise AppError(ErrorCode.INVALID_STATE, "该类别已停用，无法完成上传")

    dest_path = original_file_path(settings.upload_dir, upload.course_id, upload.id)
    rel_source_path = original_relative_path(upload.course_id, upload.id)

    _merge_chunks_streaming(tmp_dir, dest_path, total_chunks=total_chunks)
    _safe_rmtree(tmp_dir)

    try:
        probe_result = probe_video(dest_path, ffmpeg_dir=settings.ffmpeg_dir)
    except AppError as exc:
        if exc.code == ErrorCode.VIDEO_INVALID.value:
            _safe_unlink(dest_path)
            upload.status = "rejected"
            upload.reject_code = ErrorCode.VIDEO_INVALID.value
            upload.updated_at = now
            db.commit()
        else:
            _safe_unlink(dest_path)
            db.rollback()
        raise
    except BaseException:
        _safe_unlink(dest_path)
        db.rollback()
        raise

    # R-14: Strictly <= 1800 seconds (exact 1800.0 passes; > 1800.0 rejected and deleted)
    if probe_result.duration_sec > MAX_VIDEO_DURATION_SEC:
        _safe_unlink(dest_path)
        upload.status = "rejected"
        upload.reject_code = ErrorCode.VIDEO_TOO_LONG.value
        upload.updated_at = now
        db.commit()
        raise AppError(
            ErrorCode.VIDEO_TOO_LONG,
            "视频时长超过 30 分钟限制",
            details={"duration_sec": float(probe_result.duration_sec)},
        )

    duration_quantized = probe_result.duration_sec.quantize(
        _DURATION_QUANT, rounding=ROUND_HALF_UP
    )
    if duration_quantized <= Decimal("0"):
        _safe_unlink(dest_path)
        upload.status = "rejected"
        upload.reject_code = ErrorCode.VIDEO_INVALID.value
        upload.updated_at = now
        db.commit()
        raise AppError(ErrorCode.VIDEO_INVALID, "视频时长无效")

    try:
        material = Material(
            course_id=upload.course_id,
            category_id=upload.category_id,
            type="video",
            title=upload.title,
            sort=0,
            status="queued",
            required_pct=95,
            min_stay_sec=30,
            duration_sec=duration_quantized,
            body_html=None,
            source_path=rel_source_path,
            hls_dir=None,
            hls_key_enc=None,
            published_at=None,
            created_at=now,
            updated_at=now,
        )
        db.add(material)
        db.flush()

        job = TranscodeJob(
            material_id=material.id,
            status="queued",
            attempt=0,
            error=None,
            queued_at=now,
        )
        db.add(job)

        upload.status = "completed"
        upload.material_id = material.id
        upload.reject_code = None
        upload.updated_at = now

        write_audit(
            db,
            actor_type="admin",
            actor_id=admin_id,
            action="material.create",
            target_type="material",
            target_id=material.id,
            detail={
                "title": material.title,
                "type": "video",
                "course_id": material.course_id,
                "category_id": material.category_id,
                "duration_sec": float(duration_quantized),
                "upload_id": str(upload.id),
            },
            ip=client_ip,
            at=now,
        )
        db.commit()
    except BaseException:
        db.rollback()
        _safe_unlink(dest_path)
        raise

    return material.id, float(duration_quantized)


def cleanup_expired_uploads(
    db: Session,
    *,
    upload_dir: Path,
    now: datetime | None = None,
    ttl: timedelta = UPLOAD_EXPIRE_TTL,
) -> CleanupResult:
    """Mark incomplete uploads older than 48h as expired and remove their temp directories.

    Designed to be invoked by T-23 scheduled task (or directly in tests).
    """
    current_time = _ensure_utc(now if now is not None else datetime.now(timezone.utc))
    cutoff = current_time - ttl

    stale_uploads = list(
        db.scalars(
            select(Upload)
            .where(Upload.status == "uploading", Upload.created_at < cutoff)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        ).all()
    )

    expired_ids: list[uuid.UUID] = []
    removed_dirs = 0
    for upload in stale_uploads:
        upload.status = "expired"
        upload.updated_at = current_time
        expired_ids.append(upload.id)
        if _safe_rmtree(upload_tmp_dir(upload_dir, upload.id)):
            removed_dirs += 1

    db.commit()

    # Sweep any orphan directories under UPLOAD_DIR/tmp belonging to already-finished uploads
    # or unreferenced temp dirs older than ttl.
    orphan_dirs_removed = 0
    tmp_root = upload_dir / "tmp"
    if tmp_root.is_dir():
        cutoff_ts = cutoff.timestamp()
        for entry in list(tmp_root.iterdir()):
            if not entry.is_dir():
                continue
            try:
                dir_uuid = uuid.UUID(entry.name)
            except ValueError:
                continue

            row_status = db.scalar(select(Upload.status).where(Upload.id == dir_uuid))
            if row_status in {"completed", "rejected", "expired"}:
                if _safe_rmtree(entry):
                    orphan_dirs_removed += 1
            elif row_status is None:
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                if mtime < cutoff_ts and _safe_rmtree(entry):
                    orphan_dirs_removed += 1

    return CleanupResult(
        expired_upload_ids=tuple(expired_ids),
        removed_dirs=removed_dirs,
        orphan_dirs_removed=orphan_dirs_removed,
    )


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upload maintenance CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("cleanup", help="Expire incomplete uploads older than 48 hours")
    args = parser.parse_args(argv)

    if args.command == "cleanup":
        settings = load_settings()
        engine = create_db_engine(settings.sqlalchemy_database_url)
        try:
            session_factory = create_session_factory(engine)
            with session_factory() as db:
                result = cleanup_expired_uploads(db, upload_dir=settings.upload_dir)
                print(
                    f"expired={len(result.expired_upload_ids)} "
                    f"removed_dirs={result.removed_dirs} "
                    f"orphan_dirs_removed={result.orphan_dirs_removed}"
                )
        finally:
            engine.dispose()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv[1:]))
