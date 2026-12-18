"""Coach learning services: course list/detail, material open, video heartbeat, doc completion.

Implements:
- R-12: Coach sees/accesses only published courses matching their required targets.
- R-18: LAN/loopback -> 720p, WAN -> 540p HLS URL selection on material open.
- R-20: Video completion (max_pos_sec >= duration_sec * required_pct / 100) and doc completion
        (reached_bottom and server-side elapsed stay >= min_stay_sec).
- R-21: Seek cap / resume position / pause resets last_beat_at to NULL.
- R-22: Server-clock heartbeat formula with proportional grace (max 60s elapsed, max 2s grace).
- R-23: Single active play_nonce per coach session; opening another material/tab supersedes old nonce.
- R-24: Round-based required materials and atomic exam unlock in the same transaction.
"""

from __future__ import annotations

import math
import secrets
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import and_, case, exists, func, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import (
    AppSetting,
    AuthSession,
    Coach,
    CoachCourse,
    Course,
    CourseCategory,
    Material,
    Progress,
    RelearnTask,
)
from app.services.coach_course import (
    STAGE_LEARNING,
    STAGE_RELEARNING,
    get_coach_course,
    get_or_create_coach_course,
    maybe_unlock_exam,
)
from app.services.course_rules import coach_matches_course_targets, effective_pass_pct
from app.services.media import build_hls_url, default_hls_quality_for_ip

BEAT_INTERVAL_SEC = 10
MAX_BEAT_ELAPSED_SEC = Decimal("60")
MAX_BEAT_GRACE_SEC = Decimal("2")
BEAT_GRACE_RATIO = Decimal("0.2")
POS_QUANT = Decimal("0.001")


def _decimal_to_float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _make_play_nonce(material_id: int, round_no: int) -> str:
    """Create an unguessable play_nonce bound to (material_id, round_no)."""
    return f"{material_id}:{round_no}:{secrets.token_urlsafe(24)}"


def _play_nonce_matches(
    session_nonce: str | None,
    provided_nonce: str,
    *,
    material_id: int,
    round_no: int,
) -> bool:
    if not session_nonce or not provided_nonce:
        return False
    expected_prefix = f"{material_id}:{round_no}:"
    if not provided_nonce.startswith(expected_prefix):
        return False
    return secrets.compare_digest(session_nonce, provided_nonce)


def _get_accessible_published_material(
    db: Session,
    *,
    coach: Coach,
    material_id: int,
) -> Material:
    """Return a published material belonging to a required published course, or raise 404."""
    material = db.scalar(
        select(Material)
        .join(Course, Course.id == Material.course_id)
        .where(
            Material.id == material_id,
            Material.status == "published",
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
    return material


def _lock_coach_session(db: Session, *, session_id: int, coach_id: int) -> AuthSession:
    """Acquire FOR UPDATE lock on the active coach session to serialize play/heartbeat ops."""
    locked = db.scalar(
        select(AuthSession)
        .where(
            AuthSession.id == session_id,
            AuthSession.coach_id == coach_id,
            AuthSession.revoked_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise AppError(ErrorCode.AUTH_REQUIRED)
    return locked


def _get_or_create_progress(
    db: Session,
    *,
    coach_id: int,
    material_id: int,
    round_no: int,
    now: datetime,
    lock: bool = True,
) -> Progress:
    """Race-safe upsert + optional FOR UPDATE lock for a (coach_id, material_id, round) row."""
    insert_stmt = (
        pg_insert(Progress)
        .values(
            coach_id=coach_id,
            material_id=material_id,
            round=round_no,
            max_pos_sec=Decimal("0"),
            last_pos_sec=Decimal("0"),
            last_beat_at=None,
            opened_at=now,
            completed_at=None,
        )
        .on_conflict_do_nothing(
            index_elements=[Progress.coach_id, Progress.material_id, Progress.round],
        )
    )
    db.execute(insert_stmt)
    stmt = select(Progress).where(
        Progress.coach_id == coach_id,
        Progress.material_id == material_id,
        Progress.round == round_no,
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(stmt)
    if row is None:
        raise RuntimeError(
            f"Failed to fetch progress row after upsert for coach={coach_id}, material={material_id}, round={round_no}"
        )
    return row


def list_coach_courses(db: Session, *, coach: Coach) -> list[dict[str, Any]]:
    """List all published courses required for the coach in a single SQL query (R-12, T-12 #4)."""
    pub_counts = (
        select(
            Material.course_id.label("course_id"),
            func.count(Material.id).label("pub_total"),
            func.count(Progress.completed_at).label("pub_done"),
        )
        .outerjoin(
            Progress,
            and_(
                Progress.coach_id == coach.id,
                Progress.material_id == Material.id,
                Progress.round == 1,
            ),
        )
        .where(Material.status == "published")
        .group_by(Material.course_id)
        .cte("pub_counts")
    )

    relearn_counts = (
        select(
            RelearnTask.course_id.label("course_id"),
            RelearnTask.round.label("round"),
            func.count(RelearnTask.material_id).label("relearn_total"),
            func.count(Progress.completed_at).label("relearn_done"),
        )
        .join(
            Material,
            and_(
                Material.id == RelearnTask.material_id,
                Material.status == "published",
            ),
        )
        .outerjoin(
            Progress,
            and_(
                Progress.coach_id == RelearnTask.coach_id,
                Progress.material_id == RelearnTask.material_id,
                Progress.round == RelearnTask.round,
            ),
        )
        .where(
            RelearnTask.coach_id == coach.id,
            RelearnTask.cancelled_at.is_(None),
        )
        .group_by(RelearnTask.course_id, RelearnTask.round)
        .cte("relearn_counts")
    )

    eff_round = func.coalesce(CoachCourse.round, 1)
    done_expr = case(
        (eff_round == 1, func.coalesce(pub_counts.c.pub_done, 0)),
        else_=func.coalesce(relearn_counts.c.relearn_done, 0),
    )
    required_expr = case(
        (eff_round == 1, func.coalesce(pub_counts.c.pub_total, 0)),
        else_=func.coalesce(relearn_counts.c.relearn_total, 0),
    )

    stmt = (
        select(
            Course.id.label("id"),
            Course.name.label("name"),
            func.coalesce(CoachCourse.stage, literal(STAGE_LEARNING)).label("stage"),
            CoachCourse.passed_at.is_not(None).label("passed"),
            CoachCourse.best_pct.label("best_pct"),
            eff_round.label("round"),
            done_expr.label("done_count"),
            required_expr.label("required_count"),
        )
        .outerjoin(
            CoachCourse,
            and_(
                CoachCourse.course_id == Course.id,
                CoachCourse.coach_id == coach.id,
            ),
        )
        .outerjoin(pub_counts, pub_counts.c.course_id == Course.id)
        .outerjoin(
            relearn_counts,
            and_(
                relearn_counts.c.course_id == Course.id,
                relearn_counts.c.round == CoachCourse.round,
            ),
        )
        .where(
            Course.published.is_(True),
            coach_matches_course_targets(
                Course.id,
                branch_expr=coach.branch,
                team_expr=coach.team,
                board_expr=coach.board,
            ),
        )
        .order_by(Course.sort.asc(), Course.id.asc())
    )

    rows = db.execute(stmt).all()
    return [
        {
            "id": int(row.id),
            "name": str(row.name),
            "stage": str(row.stage),
            "passed": bool(row.passed),
            "best_pct": _decimal_to_float(row.best_pct),
            "round": int(row.round),
            "done_count": int(row.done_count),
            "required_count": int(row.required_count),
        }
        for row in rows
    ]


def get_coach_course_detail(
    db: Session,
    *,
    coach: Coach,
    course_id: int,
    now: datetime,
) -> dict[str, Any]:
    """Return course detail + all published materials with progress in batched queries (no N+1).

    Creates coach_courses row (round=1, stage='learning') on first open (states.md §1).
    """
    course_row = db.execute(
        select(Course, AppSetting.default_pass_pct)
        .outerjoin(AppSetting, AppSetting.id.is_(True))
        .where(
            Course.id == course_id,
            Course.published.is_(True),
            coach_matches_course_targets(
                Course.id,
                branch_expr=coach.branch,
                team_expr=coach.team,
                board_expr=coach.board,
            ),
        )
    ).first()
    if course_row is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    course: Course = course_row[0]
    default_pass_pct: int | None = course_row[1]

    coach_course = get_or_create_coach_course(
        db,
        coach_id=coach.id,
        course_id=course.id,
        now=now,
        lock=True,
    )

    # If in relearning and all remaining relearn tasks were archived (R-24), unlock now.
    if coach_course.stage == STAGE_RELEARNING:
        maybe_unlock_exam(db, coach_course, now=now)

    in_relearn_expr = exists(
        select(1).where(
            RelearnTask.coach_id == coach.id,
            RelearnTask.course_id == course.id,
            RelearnTask.round == coach_course.round,
            RelearnTask.material_id == Material.id,
            RelearnTask.cancelled_at.is_(None),
        )
    )

    mat_rows = db.execute(
        select(
            Material.id.label("id"),
            Material.title.label("title"),
            Material.type.label("type"),
            CourseCategory.name.label("category"),
            Material.duration_sec.label("duration_sec"),
            Progress.last_pos_sec.label("last_pos_sec"),
            Progress.completed_at.label("completed_at"),
            in_relearn_expr.label("in_relearn"),
        )
        .join(CourseCategory, CourseCategory.id == Material.category_id)
        .outerjoin(
            Progress,
            and_(
                Progress.coach_id == coach.id,
                Progress.material_id == Material.id,
                Progress.round == coach_course.round,
            ),
        )
        .where(
            Material.course_id == course.id,
            Material.status == "published",
        )
        .order_by(Material.sort.asc(), Material.id.asc())
    ).all()

    db.commit()

    materials_payload: list[dict[str, Any]] = []
    required_count = 0
    done_count = 0
    for row in mat_rows:
        required = True if coach_course.round == 1 else bool(row.in_relearn)
        completed = row.completed_at is not None
        if required:
            required_count += 1
            if completed:
                done_count += 1
        materials_payload.append(
            {
                "id": int(row.id),
                "title": str(row.title),
                "type": str(row.type),
                "category": str(row.category),
                "duration_sec": _decimal_to_float(row.duration_sec),
                "required": required,
                "completed": completed,
                "last_pos_sec": _decimal_to_float(row.last_pos_sec)
                if row.last_pos_sec is not None
                else 0.0,
            }
        )

    return {
        "id": course.id,
        "name": course.name,
        "stage": coach_course.stage,
        "passed": coach_course.passed_at is not None,
        "best_pct": _decimal_to_float(coach_course.best_pct),
        "round": coach_course.round,
        "done_count": done_count,
        "required_count": required_count,
        "draw_count": course.draw_count,
        "duration_min": course.duration_min,
        "pass_pct": effective_pass_pct(course, default_pass_pct),
        "materials": materials_payload,
    }


def get_coach_material(
    db: Session,
    *,
    coach: Coach,
    material_id: int,
) -> dict[str, Any]:
    """Fetch published material metadata (and sanitized body_html for docs) for a required coach."""
    material = _get_accessible_published_material(db, coach=coach, material_id=material_id)
    payload: dict[str, Any] = {
        "id": material.id,
        "course_id": material.course_id,
        "title": material.title,
        "type": material.type,
        "duration_sec": _decimal_to_float(material.duration_sec),
    }
    if material.type == "doc":
        payload["body_html"] = material.body_html
        payload["min_stay_sec"] = material.min_stay_sec
    return payload


def open_material(
    db: Session,
    *,
    coach: Coach,
    session_id: int,
    material_id: int,
    client_ip: str,
    settings: Settings,
    now: datetime,
) -> dict[str, Any]:
    """Open a material for learning, superseding any prior play_nonce in this session (R-23).

    Canonical lock order: sessions -> coach_courses -> progress.
    Clears last_beat_at and resets opened_at=now (for doc stay timer); preserves completed_at.
    """
    material = _get_accessible_published_material(db, coach=coach, material_id=material_id)

    locked_session = _lock_coach_session(db, session_id=session_id, coach_id=coach.id)
    coach_course = get_or_create_coach_course(
        db,
        coach_id=coach.id,
        course_id=material.course_id,
        now=now,
        lock=True,
    )
    play_nonce = _make_play_nonce(material.id, coach_course.round)
    locked_session.play_nonce = play_nonce

    progress = _get_or_create_progress(
        db,
        coach_id=coach.id,
        material_id=material.id,
        round_no=coach_course.round,
        now=now,
        lock=True,
    )
    progress.last_beat_at = None
    progress.opened_at = now

    db.commit()

    payload: dict[str, Any] = {
        "play_nonce": play_nonce,
        "round": coach_course.round,
        "resume_pos_sec": _decimal_to_float(progress.last_pos_sec) or 0.0,
        "max_pos_sec": _decimal_to_float(progress.max_pos_sec) or 0.0,
        "completed": progress.completed_at is not None,
        "beat_interval_sec": BEAT_INTERVAL_SEC,
    }
    if material.type == "video":
        quality = default_hls_quality_for_ip(client_ip, settings.lan_cidrs)
        payload["quality"] = quality
        if material.hls_dir:
            payload["hls_url"] = build_hls_url(material.hls_dir, quality)
    return payload


def record_video_heartbeat(
    db: Session,
    *,
    coach: Coach,
    session_id: int,
    material_id: int,
    play_nonce: str,
    position_sec: float,
    playing: bool,
    now: datetime,
) -> dict[str, Any]:
    """Process a video playback heartbeat using server clock only (R-20, R-21, R-22, R-23).

    Canonical lock order: sessions -> coach_courses -> progress.
    Material completion and exam unlock execute atomically in the same transaction.
    """
    material = _get_accessible_published_material(db, coach=coach, material_id=material_id)
    if material.type != "video" or material.duration_sec is None:
        raise AppError(ErrorCode.INVALID_STATE, "该资料不是视频，无法上报播放进度")

    locked_session = _lock_coach_session(db, session_id=session_id, coach_id=coach.id)
    coach_course = get_coach_course(
        db,
        coach_id=coach.id,
        course_id=material.course_id,
        lock=True,
    )
    if coach_course is None or not _play_nonce_matches(
        locked_session.play_nonce,
        play_nonce,
        material_id=material.id,
        round_no=coach_course.round,
    ):
        raise AppError(ErrorCode.PLAY_SUPERSEDED)

    progress = db.scalar(
        select(Progress)
        .where(
            Progress.coach_id == coach.id,
            Progress.material_id == material.id,
            Progress.round == coach_course.round,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if progress is None:
        raise AppError(ErrorCode.PLAY_SUPERSEDED)

    duration = Decimal(material.duration_sec)
    old_max = Decimal(progress.max_pos_sec)
    reported_pos = Decimal(str(position_sec))
    if reported_pos < Decimal("0"):
        reported_pos = Decimal("0")

    if progress.last_beat_at is not None:
        raw_elapsed = (now - progress.last_beat_at).total_seconds()
        clamped_elapsed = min(max(raw_elapsed, 0.0), float(MAX_BEAT_ELAPSED_SEC))
        elapsed = Decimal(f"{clamped_elapsed:.6f}")
    else:
        elapsed = Decimal("0")

    grace = min(MAX_BEAT_GRACE_SEC, elapsed * BEAT_GRACE_RATIO)
    allowed_raw = min(duration, old_max + elapsed + grace)
    allowed = allowed_raw.quantize(POS_QUANT, rounding=ROUND_DOWN)
    accepted = min(reported_pos, allowed).quantize(POS_QUANT, rounding=ROUND_DOWN)
    new_max = max(old_max, accepted)

    progress.max_pos_sec = new_max
    progress.last_pos_sec = accepted
    progress.last_beat_at = now if playing else None

    if (
        progress.completed_at is None
        and new_max * Decimal("100") >= duration * Decimal(material.required_pct)
    ):
        progress.completed_at = now
        db.flush()
        maybe_unlock_exam(db, coach_course, now=now)

    db.commit()

    return {
        "accepted_pos_sec": float(accepted),
        "max_pos_sec": float(new_max),
        "completed": progress.completed_at is not None,
        "course_stage": coach_course.stage,
    }


def complete_doc_material(
    db: Session,
    *,
    coach: Coach,
    session_id: int,
    material_id: int,
    play_nonce: str,
    reached_bottom: bool,
    now: datetime,
) -> dict[str, Any]:
    """Complete a doc material once reached_bottom=True and server-side stay >= min_stay_sec (R-20, R-23).

    Canonical lock order: sessions -> coach_courses -> progress.
    Material completion and exam unlock execute atomically in the same transaction.
    """
    material = _get_accessible_published_material(db, coach=coach, material_id=material_id)
    if material.type != "doc":
        raise AppError(ErrorCode.INVALID_STATE, "该资料不是图文资料")

    locked_session = _lock_coach_session(db, session_id=session_id, coach_id=coach.id)
    coach_course = get_coach_course(
        db,
        coach_id=coach.id,
        course_id=material.course_id,
        lock=True,
    )
    if coach_course is None or not _play_nonce_matches(
        locked_session.play_nonce,
        play_nonce,
        material_id=material.id,
        round_no=coach_course.round,
    ):
        raise AppError(ErrorCode.PLAY_SUPERSEDED)

    progress = db.scalar(
        select(Progress)
        .where(
            Progress.coach_id == coach.id,
            Progress.material_id == material.id,
            Progress.round == coach_course.round,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if progress is None:
        raise AppError(ErrorCode.PLAY_SUPERSEDED)

    if progress.completed_at is not None:
        maybe_unlock_exam(db, coach_course, now=now)
        db.commit()
        return {
            "completed": True,
            "remaining_sec": 0,
            "course_stage": coach_course.stage,
        }

    elapsed_sec = max((now - progress.opened_at).total_seconds(), 0.0)
    required_sec = float(material.min_stay_sec)
    remaining_float = max(required_sec - elapsed_sec, 0.0)
    remaining_sec = math.ceil(remaining_float) if remaining_float > 0.0 else 0

    if reached_bottom and elapsed_sec >= required_sec:
        progress.completed_at = now
        db.flush()
        maybe_unlock_exam(db, coach_course, now=now)
        db.commit()
        return {
            "completed": True,
            "remaining_sec": 0,
            "course_stage": coach_course.stage,
        }

    db.commit()
    return {
        "completed": False,
        "remaining_sec": remaining_sec,
        "course_stage": coach_course.stage,
    }
