"""Coach exam endpoints (T-15 & T-16, api.md §4): start, active fetch, save, events, submit, result, history."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, StrictStr
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import CoachAuth, get_now, require_coach
from app.errors import AppError, ErrorCode
from app.services.exam_finish import (
    CourseExamListResponse,
    ExamEventResponse,
    ExamEventType,
    ExamResultResponse,
    get_exam_result,
    list_course_exams,
    record_exam_event,
    resolve_effective_now,
    submit_exam,
    sweep_coach_expired_exams,
    sweep_exam_if_expired,
)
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


class ExamEventRequest(BaseModel):
    type: ExamEventType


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
    use_db_clock = _use_db_clock(request)
    effective_now = resolve_effective_now(db, now=now, use_db_clock=use_db_clock)
    sweep_coach_expired_exams(db, coach_id=int(auth.coach.id), now=effective_now)

    exam_payload, created = start_exam(
        db,
        coach=auth.coach,
        course_id=course_id,
        now=now,
        use_db_clock=use_db_clock,
    )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    response.headers["Cache-Control"] = "no-store"
    return exam_payload


@router.get(
    "/api/courses/{course_id}/exams",
    response_model=CourseExamListResponse,
)
def get_course_exams(
    course_id: int,
    request: Request,
    response: Response,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> CourseExamListResponse:
    result = list_course_exams(
        db,
        coach=auth.coach,
        course_id=course_id,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
    response.headers["Cache-Control"] = "no-store"
    return result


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
    use_db_clock = _use_db_clock(request)
    effective_now = resolve_effective_now(db, now=now, use_db_clock=use_db_clock)
    sweep_exam_if_expired(
        db,
        exam_id=exam_id,
        coach_id=int(auth.coach.id),
        now=effective_now,
    )

    exam_payload = get_active_exam(
        db,
        coach=auth.coach,
        exam_id=exam_id,
        now=now,
        use_db_clock=use_db_clock,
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
    use_db_clock = _use_db_clock(request)
    try:
        return save_exam_item_answer(
            db,
            coach=auth.coach,
            exam_id=exam_id,
            seq=seq,
            chosen=list(payload.chosen),
            now=now,
            use_db_clock=use_db_clock,
        )
    except AppError as exc:
        if exc.code == ErrorCode.EXAM_CLOSED.value:
            effective_now = resolve_effective_now(db, now=now, use_db_clock=use_db_clock)
            sweep_exam_if_expired(
                db,
                exam_id=exam_id,
                coach_id=int(auth.coach.id),
                now=effective_now,
            )
        raise


@router.post(
    "/api/exams/{exam_id}/events",
    response_model=ExamEventResponse,
)
def post_exam_event(
    exam_id: int,
    payload: ExamEventRequest,
    request: Request,
    response: Response,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> ExamEventResponse:
    result = record_exam_event(
        db,
        coach=auth.coach,
        exam_id=exam_id,
        event_type=payload.type,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post(
    "/api/exams/{exam_id}/submit",
    response_model=ExamResultResponse,
)
def post_submit_exam(
    exam_id: int,
    request: Request,
    response: Response,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> ExamResultResponse:
    result = submit_exam(
        db,
        coach=auth.coach,
        exam_id=exam_id,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get(
    "/api/exams/{exam_id}/result",
    response_model=ExamResultResponse,
)
def get_result(
    exam_id: int,
    request: Request,
    response: Response,
    auth: CoachAuth = Depends(require_coach),
    db: Session = Depends(get_db),
    now: datetime = Depends(get_now),
) -> ExamResultResponse:
    result = get_exam_result(
        db,
        coach=auth.coach,
        exam_id=exam_id,
        now=now,
        use_db_clock=_use_db_clock(request),
    )
    response.headers["Cache-Control"] = "no-store"
    return result
