"""Coach learning endpoints (api.md §3): courses, course detail, material view/open/heartbeat/doc-complete."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import CoachAuth, get_app_settings, get_client_ip, get_now, require_coach
from app.services.progress import (
    complete_doc_material,
    get_coach_course_detail,
    get_coach_material,
    list_coach_courses,
    open_material,
    record_video_heartbeat,
)

router = APIRouter(tags=["learn"])


class HeartbeatRequest(BaseModel):
    play_nonce: str = Field(min_length=1, max_length=256)
    position_sec: float = Field(ge=0.0, allow_inf_nan=False)
    playing: bool


class DocCompleteRequest(BaseModel):
    play_nonce: str = Field(min_length=1, max_length=256)
    reached_bottom: bool


@router.get("/api/courses")
def get_courses(
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
) -> dict[str, list[dict[str, Any]]]:
    items = list_coach_courses(db, coach=auth.coach)
    return {"items": items}


@router.get("/api/courses/{course_id}")
def get_course_detail(
    course_id: int,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return get_coach_course_detail(db, coach=auth.coach, course_id=course_id, now=now)


@router.get("/api/materials/{material_id}")
def get_material(
    material_id: int,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return get_coach_material(db, coach=auth.coach, material_id=material_id)


@router.post("/api/materials/{material_id}/open")
def post_open_material(
    material_id: int,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return open_material(
        db,
        coach=auth.coach,
        session_id=auth.session.id,
        material_id=material_id,
        client_ip=client_ip,
        settings=settings,
        now=now,
    )


@router.post("/api/materials/{material_id}/heartbeat")
def post_video_heartbeat(
    material_id: int,
    payload: HeartbeatRequest,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return record_video_heartbeat(
        db,
        coach=auth.coach,
        session_id=auth.session.id,
        material_id=material_id,
        play_nonce=payload.play_nonce,
        position_sec=payload.position_sec,
        playing=payload.playing,
        now=now,
    )


@router.post("/api/materials/{material_id}/doc-complete")
def post_doc_complete(
    material_id: int,
    payload: DocCompleteRequest,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> dict[str, Any]:
    return complete_doc_material(
        db,
        coach=auth.coach,
        session_id=auth.session.id,
        material_id=material_id,
        play_nonce=payload.play_nonce,
        reached_bottom=payload.reached_bottom,
        now=now,
    )
