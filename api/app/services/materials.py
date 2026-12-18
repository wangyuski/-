"""Admin material management service: doc CRUD, publish, archive, retry, and safe source deletion.

Implements R-13, R-16, R-20, R-45, states.md §3, and api.md §5 & §7.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import Course, CourseCategory, Material, TranscodeJob
from app.services.audit import write_audit
from app.services.course_rules import enforce_published_course_rules, lock_course
from app.services.media import hls_renditions_exist, retry_failed_material_transcode
from app.services.sanitize import sanitize_html
from app.services.uploads import resolve_source_path

logger = logging.getLogger(__name__)

VALID_MATERIAL_STATUSES: frozenset[str] = frozenset(
    {"queued", "transcoding", "failed", "ready", "published", "archived"}
)
PUBLISHABLE_STATUSES: frozenset[str] = frozenset({"ready", "archived"})


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def serialize_job(job: TranscodeJob | None) -> dict[str, Any] | None:
    if job is None:
        return None
    return {
        "status": job.status,
        "attempt": job.attempt,
        "error": job.error,
    }


def serialize_material(
    material: Material,
    *,
    category_name: str | None = None,
    latest_job: TranscodeJob | None = None,
) -> dict[str, Any]:
    return {
        "id": material.id,
        "course_id": material.course_id,
        "category_id": material.category_id,
        "category_name": category_name,
        "type": material.type,
        "title": material.title,
        "sort": material.sort,
        "status": material.status,
        "required_pct": material.required_pct,
        "min_stay_sec": material.min_stay_sec,
        "duration_sec": float(material.duration_sec) if material.duration_sec is not None else None,
        "body_html": material.body_html,
        "published_at": _format_dt(material.published_at),
        "created_at": _format_dt(material.created_at),
        "updated_at": _format_dt(material.updated_at),
        "job": serialize_job(latest_job),
    }


def _load_category_names(db: Session, category_ids: set[int]) -> dict[int, str]:
    if not category_ids:
        return {}
    rows = db.execute(
        select(CourseCategory.id, CourseCategory.name).where(CourseCategory.id.in_(category_ids))
    ).all()
    return {int(cid): str(name) for cid, name in rows}


def _load_latest_jobs(db: Session, material_ids: list[int]) -> dict[int, TranscodeJob]:
    if not material_ids:
        return {}
    latest_ids_subq = (
        select(func.max(TranscodeJob.id))
        .where(TranscodeJob.material_id.in_(material_ids))
        .group_by(TranscodeJob.material_id)
    )
    jobs = db.scalars(select(TranscodeJob).where(TranscodeJob.id.in_(latest_ids_subq))).all()
    return {int(job.material_id): job for job in jobs}


def _load_single_material_extras(
    db: Session,
    material: Material,
) -> tuple[str | None, TranscodeJob | None]:
    category_name = db.scalar(
        select(CourseCategory.name).where(CourseCategory.id == material.category_id)
    )
    latest_job = db.scalar(
        select(TranscodeJob)
        .where(TranscodeJob.material_id == material.id)
        .order_by(TranscodeJob.id.desc())
        .limit(1)
    )
    return category_name, latest_job


def delete_video_source_file(path: Path) -> bool:
    """Delete an original uploaded video file after publish commit (R-16, T-11 #3).

    Returns True if deleted or already absent; logs an error and returns False on OS failure
    so a scheduled cleanup task can retry without rolling back the published state.
    """
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        logger.info("Original video source file already absent when publishing: %s", path)
        return True
    except OSError:
        logger.error(
            "Failed to delete original video source file after publish commit (will be retried by cleanup): %s",
            path,
            exc_info=True,
        )
        return False


def list_materials(
    db: Session,
    *,
    course_id: int | None = None,
    category_id: int | None = None,
    status_filter: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """List materials with optional course/category/status filtering and latest transcode job."""
    conditions: list[Any] = []
    if course_id is not None:
        conditions.append(Material.course_id == course_id)
    if category_id is not None:
        conditions.append(Material.category_id == category_id)
    if status_filter is not None:
        clean_status = status_filter.strip()
        if clean_status not in VALID_MATERIAL_STATUSES:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "资料状态筛选值无效",
                details={"fields": [{"field": "status", "reason": "状态值无效"}]},
            )
        conditions.append(Material.status == clean_status)

    count_stmt = select(func.count(Material.id))
    query_stmt = select(Material)
    for cond in conditions:
        count_stmt = count_stmt.where(cond)
        query_stmt = query_stmt.where(cond)

    total = int(db.scalar(count_stmt) or 0)
    offset = (page - 1) * page_size
    materials = list(
        db.scalars(
            query_stmt.order_by(Material.sort.asc(), Material.id.asc())
            .offset(offset)
            .limit(page_size)
        ).all()
    )

    cat_names = _load_category_names(db, {m.category_id for m in materials})
    latest_jobs = _load_latest_jobs(db, [m.id for m in materials])

    return {
        "items": [
            serialize_material(
                m,
                category_name=cat_names.get(m.category_id),
                latest_job=latest_jobs.get(m.id),
            )
            for m in materials
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_material(db: Session, material_id: int) -> dict[str, Any]:
    """Fetch a single material with category name and latest transcode job."""
    material = db.scalar(select(Material).where(Material.id == material_id))
    if material is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")
    category_name, latest_job = _load_single_material_extras(db, material)
    return serialize_material(material, category_name=category_name, latest_job=latest_job)


def create_doc_material(
    db: Session,
    *,
    admin_id: int,
    course_id: int,
    category_id: int,
    title: str,
    body_html: str,
    min_stay_sec: int = 30,
    sort: int = 0,
    client_ip: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Create a sanitized doc material in status='ready' (R-13, R-20, states.md §3)."""
    clean_title = title.strip()
    if not clean_title:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "资料标题不能为空",
            details={"fields": [{"field": "title", "reason": "资料标题不能为空"}]},
        )

    if min_stay_sec < 0:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "最低停留秒数不能小于 0",
            details={"fields": [{"field": "min_stay_sec", "reason": "最低停留秒数不能小于 0"}]},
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
    if not category.active:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "该类别已停用，不能用于新建资料",
            details={"fields": [{"field": "category_id", "reason": "该类别已停用，不能用于新建资料"}]},
        )

    sanitized_html = sanitize_html(body_html)

    material = Material(
        course_id=course.id,
        category_id=category.id,
        type="doc",
        title=clean_title,
        sort=sort,
        status="ready",
        required_pct=95,
        min_stay_sec=min_stay_sec,
        duration_sec=None,
        body_html=sanitized_html,
        source_path=None,
        hls_dir=None,
        hls_key_enc=None,
        published_at=None,
        created_at=now,
        updated_at=now,
    )
    db.add(material)
    db.flush()

    write_audit(
        db,
        actor_type="admin",
        actor_id=admin_id,
        action="material.create",
        target_type="material",
        target_id=material.id,
        detail={
            "title": material.title,
            "type": "doc",
            "course_id": material.course_id,
            "category_id": material.category_id,
            "min_stay_sec": material.min_stay_sec,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(material)
    return serialize_material(material, category_name=category.name, latest_job=None)


def update_material(
    db: Session,
    *,
    material_id: int,
    admin_id: int,
    fields_set: set[str],
    title: str | None = None,
    sort: int | None = None,
    category_id: int | None = None,
    required_pct: int | None = None,
    min_stay_sec: int | None = None,
    body_html: str | None = None,
    client_ip: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Update material metadata/body_html; enforces R-45 when category changes on a published course."""
    course_id = db.scalar(select(Material.course_id).where(Material.id == material_id))
    if course_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    course = lock_course(db, course_id, lock_settings=True)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    material = db.scalar(
        select(Material)
        .where(Material.id == material_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if material is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    field_errors: list[dict[str, str]] = []

    new_title = material.title
    if "title" in fields_set:
        if title is None or not title.strip():
            field_errors.append({"field": "title", "reason": "资料标题不能为空"})
        else:
            new_title = title.strip()

    new_sort = material.sort
    if "sort" in fields_set:
        if sort is None:
            field_errors.append({"field": "sort", "reason": "排序值必须为整数"})
        else:
            new_sort = sort

    new_required_pct = material.required_pct
    if "required_pct" in fields_set:
        if required_pct is None or not (1 <= required_pct <= 100):
            field_errors.append({"field": "required_pct", "reason": "完成比例必须在 1 到 100 之间"})
        else:
            new_required_pct = required_pct

    new_min_stay_sec = material.min_stay_sec
    if "min_stay_sec" in fields_set:
        if min_stay_sec is None or min_stay_sec < 0:
            field_errors.append({"field": "min_stay_sec", "reason": "最低停留秒数不能小于 0"})
        else:
            new_min_stay_sec = min_stay_sec

    new_body_html = material.body_html
    if "body_html" in fields_set:
        if material.type != "doc":
            field_errors.append({"field": "body_html", "reason": "视频资料不支持修改图文正文"})
        elif body_html is None:
            field_errors.append({"field": "body_html", "reason": "图文正文不能为空"})
        else:
            new_body_html = sanitize_html(body_html)

    new_category_id = material.category_id
    if "category_id" in fields_set:
        if category_id is None:
            field_errors.append({"field": "category_id", "reason": "类别不能为空"})
        else:
            new_category_id = category_id

    if field_errors:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            field_errors[0]["reason"],
            details={"fields": field_errors},
        )

    category_changed = new_category_id != material.category_id
    if category_changed:
        target_category = db.scalar(
            select(CourseCategory).where(CourseCategory.id == new_category_id)
        )
        if target_category is None:
            raise AppError(ErrorCode.NOT_FOUND, "类别不存在")
        if target_category.course_id != material.course_id:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "所选类别不属于该课程",
                details={"fields": [{"field": "category_id", "reason": "所选类别不属于该课程"}]},
            )
        if not target_category.active:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "该类别已停用，不能切换到停用类别",
                details={"fields": [{"field": "category_id", "reason": "该类别已停用，不能切换到停用类别"}]},
            )

    changes: dict[str, dict[str, Any]] = {}

    def _apply(field: str, new_val: Any) -> None:
        old_val = getattr(material, field)
        if old_val != new_val:
            changes[field] = {"before": old_val, "after": new_val}
            setattr(material, field, new_val)

    _apply("title", new_title)
    _apply("sort", new_sort)
    _apply("category_id", new_category_id)
    _apply("required_pct", new_required_pct)
    _apply("min_stay_sec", new_min_stay_sec)
    if material.type == "doc":
        _apply("body_html", new_body_html)

    if changes:
        material.updated_at = now

    # R-45: Changing category on a published material of a published course must pass publish_blockers
    if category_changed:
        enforce_published_course_rules(
            db,
            material.course_id,
            message="修改资料类别会破坏已发布课程的发布条件",
        )

    write_audit(
        db,
        actor_type="admin",
        actor_id=admin_id,
        action="material.update",
        target_type="material",
        target_id=material.id,
        detail={
            "title": material.title,
            "course_id": material.course_id,
            "changes": changes,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(material)
    category_name, latest_job = _load_single_material_extras(db, material)
    return serialize_material(material, category_name=category_name, latest_job=latest_job)


def publish_material(
    db: Session,
    *,
    settings: Settings,
    material_id: int,
    admin_id: int,
    client_ip: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Publish a ready/archived material (states.md §3, R-16).

    For video materials:
    1. Verifies BOTH 720p/index.m3u8 and 540p/index.m3u8 exist on disk before updating DB.
    2. Sets status='published', published_at=now, clears source_path=None, writes audit log.
    3. Commits DB transaction FIRST.
    4. ONLY AFTER commit succeeds, deletes original source file from disk; failures are logged
       without rolling back so cleanup can retry.
    """
    course_id = db.scalar(select(Material.course_id).where(Material.id == material_id))
    if course_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    course = lock_course(db, course_id, lock_settings=False)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    material = db.scalar(
        select(Material)
        .where(Material.id == material_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if material is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    if material.status not in PUBLISHABLE_STATUSES:
        raise AppError(ErrorCode.INVALID_STATE, "只有就绪或已下架的资料可以发布")

    is_video = material.type == "video"
    if is_video:
        if not material.hls_dir or material.hls_key_enc is None:
            raise AppError(ErrorCode.INVALID_STATE, "视频尚未完成转码，无法发布")
        if not hls_renditions_exist(settings.hls_dir, material.hls_dir):
            raise AppError(ErrorCode.INVALID_STATE, "视频 720p 或 540p HLS 文件缺失，无法发布")

    old_status = material.status
    old_source_path = material.source_path
    hls_dir = material.hls_dir

    material.status = "published"
    material.published_at = now
    material.updated_at = now
    if is_video:
        material.source_path = None

    write_audit(
        db,
        actor_type="admin",
        actor_id=admin_id,
        action="material.publish",
        target_type="material",
        target_id=material.id,
        detail={
            "title": material.title,
            "type": material.type,
            "course_id": material.course_id,
            "category_id": material.category_id,
            "changes": {"status": {"before": old_status, "after": "published"}},
            "source_cleared": bool(is_video and old_source_path),
        },
        ip=client_ip,
        at=now,
    )

    # Commit DB transaction BEFORE touching the original video file on disk (T-11 #3, R-16)
    db.commit()
    db.refresh(material)

    if is_video and old_source_path:
        # Re-verify both HLS renditions exist right before deleting the original file
        if hls_renditions_exist(settings.hls_dir, hls_dir):
            source_file = resolve_source_path(settings.upload_dir, old_source_path)
            delete_video_source_file(source_file)
        else:
            logger.error(
                "Skipped deleting original video file for material %s because HLS renditions are missing",
                material.id,
            )

    category_name, latest_job = _load_single_material_extras(db, material)
    return serialize_material(material, category_name=category_name, latest_job=latest_job)


def archive_material(
    db: Session,
    *,
    material_id: int,
    admin_id: int,
    client_ip: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Archive a published material after locking the course and enforcing R-45 publish_blockers."""
    course_id = db.scalar(select(Material.course_id).where(Material.id == material_id))
    if course_id is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    course = lock_course(db, course_id, lock_settings=True)
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    material = db.scalar(
        select(Material)
        .where(Material.id == material_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if material is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    if material.status != "published":
        raise AppError(ErrorCode.INVALID_STATE, "只有已发布的资料可以下架")

    material.status = "archived"
    material.updated_at = now

    # R-45: Archiving cannot violate publish_blockers on a published course
    enforce_published_course_rules(
        db,
        material.course_id,
        message="下架该资料会破坏已发布课程的发布条件",
    )

    write_audit(
        db,
        actor_type="admin",
        actor_id=admin_id,
        action="material.archive",
        target_type="material",
        target_id=material.id,
        detail={
            "title": material.title,
            "type": material.type,
            "course_id": material.course_id,
            "category_id": material.category_id,
            "changes": {"status": {"before": "published", "after": "archived"}},
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(material)
    category_name, latest_job = _load_single_material_extras(db, material)
    return serialize_material(material, category_name=category_name, latest_job=latest_job)


def retry_material(
    db: Session,
    *,
    material_id: int,
    admin_id: int,
    client_ip: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Retry a failed video material transcode (failed -> queued + new TranscodeJob + audit log)."""
    material, new_job = retry_failed_material_transcode(
        db,
        material_id=material_id,
        now=now,
        commit=False,
    )

    write_audit(
        db,
        actor_type="admin",
        actor_id=admin_id,
        action="material.retry",
        target_type="material",
        target_id=material.id,
        detail={
            "title": material.title,
            "type": material.type,
            "course_id": material.course_id,
            "job_id": new_job.id,
            "changes": {"status": {"before": "failed", "after": "queued"}},
        },
        ip=client_ip,
        at=now,
    )
    db.commit()
    db.refresh(material)
    db.refresh(new_job)
    category_name = db.scalar(
        select(CourseCategory.name).where(CourseCategory.id == material.category_id)
    )
    return serialize_material(material, category_name=category_name, latest_job=new_job)
