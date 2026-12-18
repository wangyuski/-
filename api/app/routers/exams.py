"""Coach exam endpoints (T-15, api.md §4): start exam, get active exam, save item answer."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, StrictStr
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import CoachAuth, get_now, require_coach
from app.services.exam_start import (
    ExamActiveResponse,
    SaveExamItemResponse,
    get_active_exam,
    save_exam_item_answer,
    start_exam,
)

router = APIRouter(tags=["exams"])


class SaveExamItemRequest(BaseModel):
    chosen: list[StrictStr]


def _use_db_clock(request: Request) -> bool:
    return getattr(request.app.state, "clock", None) is None


@router.post(
    "/api/courses/{course_id}/exams",
    response_model=ExamActiveResponse,
)
def post_start_exam(
    course_id: int,
    request: Request,
    response: Response,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> ExamActiveResponse:
    exam_payload, created = start_exam(
        db,
        coach=auth.coach,
        course_id=course_id,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    response.headers["Cache-Control"] = "no-store"
    return exam_payload


@router.get(
    "/api/exams/{exam_id}",
    response_model=ExamActiveResponse,
)
def get_exam(
    exam_id: int,
    request: Request,
    response: Response,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> ExamActiveResponse:
    exam_payload = get_active_exam(
        db,
        coach=auth.coach,
        exam_id=exam_id,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
    response.headers["Cache-Control"] = "no-store"
    return exam_payload


@router.put(
    "/api/exams/{exam_id}/items/{seq}",
    response_model=SaveExamItemResponse,
)
def put_exam_item(
    exam_id: int,
    seq: int,
    payload: SaveExamItemRequest,
    request: Request,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> SaveExamItemResponse:
    return save_exam_item_answer(
        db,
        coach=auth.coach,
        exam_id=exam_id,
        seq=seq,
        chosen=list(payload.chosen),
        now=now,
        use_db_clock=_use_db_clock(request),
    )
