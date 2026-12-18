"""Coach authentication endpoints: login, PIN change, logout, and /api/me."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_db
from app.deps import (
    CoachAuth,
    get_app_settings,
    get_client_ip,
    get_now,
    require_coach_allow_pin_change,
)
from app.services.auth import (
    authenticate_coach,
    change_coach_pin,
    clear_coach_cookie,
    get_coach_open_exam_id,
    logout_coach_session,
    serialize_coach_summary,
    set_coach_cookie,
)

router = APIRouter(tags=["auth_coach"])


class CoachLoginRequest(BaseModel):
    phone: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=100)
    pin: str = Field(min_length=1, max_length=32)
    device_id: str | None = Field(default=None, max_length=128)


class CoachPinChangeRequest(BaseModel):
    old_pin: str = Field(min_length=1, max_length=32)
    new_pin: str = Field(min_length=1, max_length=32)


@router.post("/api/auth/coach/login")
def coach_login(
    payload: CoachLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    client_ip: str = Depends(get_client_ip),
    now: datetime = Depends(get_now),
) -> dict[str, object]:
    coach, _session, token = authenticate_coach(
        db,
        settings=settings,
        phone=payload.phone,
        name=payload.name,
        pin=payload.pin,
        device_id=payload.device_id,
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
        now=now,
    )
    set_coach_cookie(response, token, settings)
    return {
        "coach": serialize_coach_summary(coach),
        "must_change_pin": coach.pin_must_change,
    }


@router.post("/api/auth/coach/pin")
def coach_change_pin(
    payload: CoachPinChangeRequest,
    auth: CoachAuth = Depends(require_coach_allow_pin_change),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    now: datetime = Depends(get_now),
) -> dict[str, bool]:
    change_coach_pin(
        db,
        settings=settings,
        coach_id=auth.coach.id,
        old_pin=payload.old_pin,
        new_pin=payload.new_pin,
        now=now,
    )
    return {"ok": True}


@router.post("/api/auth/coach/logout")
def coach_logout(
    response: Response,
    auth: CoachAuth = Depends(require_coach_allow_pin_change),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    now: datetime = Depends(get_now),
) -> dict[str, bool]:
    logout_coach_session(db, session_id=auth.session.id, now=now)
    clear_coach_cookie(response, settings)
    return {"ok": True}


@router.get("/api/me")
def coach_me(
    auth: CoachAuth = Depends(require_coach_allow_pin_change),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    open_exam_id = get_coach_open_exam_id(db, coach_id=auth.coach.id)
    return {
        "coach": serialize_coach_summary(auth.coach),
        "must_change_pin": auth.coach.pin_must_change,
        "open_exam_id": open_exam_id,
    }
