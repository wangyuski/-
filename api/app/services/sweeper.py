"""Background exam timeout sweeper (R-35, states.md §2, T-16 #5).

Runs every 30 seconds inside the API process in a daemon thread.
Uses PostgreSQL session-level `pg_try_advisory_lock` on a pinned SQLAlchemy
Connection (NOT a Session) so across multiple uvicorn workers at most one worker
sweeps expired exams at any time, and the exact same DBAPI connection executes
both `pg_try_advisory_lock` and `pg_advisory_unlock`.
Each expired exam is finished in its own isolated database session/transaction so
a failure on one exam never blocks sweeping the remaining expired exams.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import Engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.models import Exam
from app.services.exam_finish import finish_exam_with_status

logger = logging.getLogger(__name__)

SWEEPER_INTERVAL_SEC: float = 30.0
SWEEPER_ADVISORY_LOCK_ID: int = 801_600_001

NowFn = Callable[[], datetime | None]


def _resolve_engine(session_factory: sessionmaker[Session]) -> Engine:
    bind = session_factory.kw.get("bind")
    if bind is None:
        raise RuntimeError("session_factory must be bound to an Engine")
    if isinstance(bind, Engine):
        return bind
    return bind.engine


def sweep_expired_exams_once(
    session_factory: sessionmaker[Session],
    now_fn: NowFn | None = None,
) -> int:
    """Acquire PostgreSQL advisory lock on a pinned connection and sweep all expired open exams.

    Returns the number of expired exams newly finalized in this sweep tick.
    Returns 0 immediately if another worker currently holds the advisory lock.
    """
    engine = _resolve_engine(session_factory)
    lock_acquired = False
    finished_count = 0

    with engine.connect() as lock_conn:
        try:
            lock_acquired = bool(
                lock_conn.scalar(select(func.pg_try_advisory_lock(SWEEPER_ADVISORY_LOCK_ID)))
            )
            if not lock_acquired:
                lock_conn.rollback()
                return 0

            now_val = now_fn() if now_fn is not None else None
            if now_val is None:
                db_now = lock_conn.scalar(select(func.now()))
                if not isinstance(db_now, datetime):
                    lock_conn.rollback()
                    return 0
                now_val = db_now

            expired_ids = list(
                lock_conn.scalars(
                    select(Exam.id)
                    .where(
                        Exam.submitted_at.is_(None),
                        Exam.deadline_at <= now_val,
                    )
                    .order_by(Exam.deadline_at.asc(), Exam.id.asc())
                ).all()
            )
            # End the read transaction while keeping this exact DBAPI connection pinned
            # to `lock_conn` so the session-level advisory lock stays bound to this connection.
            lock_conn.rollback()

            for exam_id in expired_ids:
                exam_session = session_factory()
                try:
                    _result, newly_finished = finish_exam_with_status(
                        exam_session,
                        exam_id=int(exam_id),
                        reason="timeout",
                        now=now_val,
                    )
                    if newly_finished:
                        finished_count += 1
                except Exception:
                    exam_session.rollback()
                    logger.exception(
                        "Exam timeout sweeper failed to finalize exam_id=%s",
                        exam_id,
                    )
                finally:
                    exam_session.close()

            return finished_count
        finally:
            if lock_acquired:
                unlocked = False
                try:
                    unlocked = bool(
                        lock_conn.scalar(
                            select(func.pg_advisory_unlock(SWEEPER_ADVISORY_LOCK_ID))
                        )
                    )
                    lock_conn.commit()
                except SQLAlchemyError:
                    logger.warning(
                        "Failed to explicitly release sweeper advisory lock; invalidating connection",
                        exc_info=True,
                    )
                if not unlocked:
                    logger.warning(
                        "Sweeper advisory unlock returned False or failed; invalidating connection"
                    )
                    try:
                        lock_conn.invalidate()
                    except SQLAlchemyError:
                        pass


class ExamTimeoutSweeper:
    """Daemon thread periodically sweeping expired open exams every `interval_sec` seconds."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        interval_sec: float = SWEEPER_INTERVAL_SEC,
        now_fn: NowFn | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._interval_sec = float(interval_sec)
        self._now_fn = now_fn
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="exam-timeout-sweeper",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.wait(self._interval_sec):
            try:
                sweep_expired_exams_once(
                    self._session_factory,
                    now_fn=self._now_fn,
                )
            except Exception:
                logger.exception("Exam timeout sweeper tick encountered an unexpected error")
