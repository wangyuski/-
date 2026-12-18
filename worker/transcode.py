"""Nightly encrypted HLS transcoding worker (R-15, R-16, states.md §3, T-10).

Usage:
  (cd api && PYTHONPATH=.. python -m worker.transcode --until 07:00)
  (cd api && PYTHONPATH=.. python -m worker.transcode --once)
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone, tzinfo
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_REPO_ROOT = Path(__file__).resolve().parents[1]
_API_DIR = _REPO_ROOT / "api"
if _API_DIR.is_dir() and str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

from sqlalchemy import and_, func, or_, select, update  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.config import Settings, load_settings  # noqa: E402
from app.db import create_db_engine, create_session_factory  # noqa: E402
from app.models import Material, TranscodeJob  # noqa: E402
from app.services.crypto import encrypt_bytes  # noqa: E402
from app.services.media import (  # noqa: E402
    HLS_RENDITIONS,
    MAX_TRANSCODE_ATTEMPTS,
    build_hls_transcode_command,
    build_low_priority_popen_args,
    generate_hls_key_and_iv,
    sanitize_transcode_error,
    verify_hls_output,
    write_hls_key_info,
)
from app.services.uploads import resolve_source_path  # noqa: E402

logger = logging.getLogger("worker.transcode")

STALE_HEARTBEAT_TTL = timedelta(minutes=10)
DEFAULT_HEARTBEAT_INTERVAL_SEC = 30.0
DEFAULT_POLL_INTERVAL_SEC = 10.0
DEFAULT_UNTIL_HHMM = "07:00"
_MAX_STDERR_CAPTURE_BYTES = 64 * 1024
_STAGING_DIR_PREFIX = ".tmp_"

try:
    SHANGHAI_TZ: tzinfo = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    SHANGHAI_TZ = timezone(timedelta(hours=8))

ClockFn = Callable[[], datetime]
SleepFn = Callable[[float], None]
HeartbeatCallback = Callable[[], None]


class FFmpegTranscodeError(RuntimeError):
    """Raised when the FFmpeg subprocess exits with a non-zero status code."""


@dataclass(frozen=True)
class ClaimedJob:
    """Snapshot of a claimed transcode job ready for execution."""

    job_id: int
    material_id: int
    course_id: int
    source_path: str
    duration_sec: Decimal
    attempt: int


def utc_now() -> datetime:
    """Return current UTC timestamp."""
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_rmtree(path: Path | None) -> bool:
    """Best-effort recursive directory removal; returns True if removed."""
    if path is None or not path.exists():
        return False
    try:
        shutil.rmtree(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("Failed to remove directory: %s", path, exc_info=True)
        return False


def _is_one_running_conflict(exc: IntegrityError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    diag = getattr(orig, "diag", None)
    if getattr(diag, "constraint_name", None) == "transcode_one_running":
        return True
    return "transcode_one_running" in str(orig)


def parse_hhmm(raw: str) -> dt_time:
    """Parse HH:MM 24-hour wall-clock time string."""
    parts = raw.strip().split(":")
    if len(parts) != 2 or not all(p.isascii() and p.isdigit() for p in parts):
        raise ValueError(f"--until 格式必须为 HH:MM，当前值: {raw!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"--until 时间超出范围: {raw!r}")
    return dt_time(hour=hour, minute=minute)


def compute_until_cutoff(start_utc: datetime, until_hhmm: str) -> datetime:
    """Compute the Asia/Shanghai cutoff timestamp as UTC for `--until HH:MM` (R-15).

    Rules:
    - If today's HH:MM is still in the future (e.g. started 01:30, --until 07:00),
      the cutoff is today at HH:MM.
    - If today's HH:MM passed >= 12 hours ago (e.g. started 22:00, --until 07:00),
      the cutoff is tomorrow at HH:MM (overnight window).
    - If today's HH:MM passed < 12 hours ago (e.g. started 07:05, --until 07:00),
      the cutoff is already reached so no new jobs will be claimed.
    """
    target = parse_hhmm(until_hhmm)
    start_local = _ensure_utc(start_utc).astimezone(SHANGHAI_TZ)
    candidate = start_local.replace(
        hour=target.hour,
        minute=target.minute,
        second=0,
        microsecond=0,
    )
    if candidate <= start_local and (start_local - candidate) >= timedelta(hours=12):
        candidate = candidate + timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def _apply_failure_transition(
    job: TranscodeJob,
    material: Material | None,
    *,
    error_message: str,
    now: datetime,
) -> None:
    """Apply states.md §3 failure transition on an already-locked job and material."""
    if job.attempt < MAX_TRANSCODE_ATTEMPTS:
        job.status = "queued"
        job.error = error_message
        job.heartbeat_at = None
        job.finished_at = None
        if material is not None and material.status == "transcoding":
            material.status = "queued"
            material.updated_at = now
    else:
        job.status = "failed"
        job.error = error_message
        job.finished_at = now
        if material is not None and material.status == "transcoding":
            material.status = "failed"
            material.updated_at = now


def recover_stale_jobs(
    db: Session,
    *,
    now: datetime | None = None,
    stale_after: timedelta = STALE_HEARTBEAT_TTL,
) -> list[int]:
    """Recover running jobs whose heartbeat has not updated for >10 minutes (states.md §3).

    Treats each stale running job as a failed attempt:
    - attempt < 3: re-queues job and material to 'queued'
    - attempt >= 3: marks job and material as 'failed'
    """
    current_time = _ensure_utc(now if now is not None else utc_now())
    cutoff = current_time - stale_after

    stale_jobs = list(
        db.scalars(
            select(TranscodeJob)
            .where(
                TranscodeJob.status == "running",
                or_(
                    and_(
                        TranscodeJob.heartbeat_at.is_not(None),
                        TranscodeJob.heartbeat_at < cutoff,
                    ),
                    and_(
                        TranscodeJob.heartbeat_at.is_(None),
                        TranscodeJob.started_at.is_not(None),
                        TranscodeJob.started_at < cutoff,
                    ),
                    and_(
                        TranscodeJob.heartbeat_at.is_(None),
                        TranscodeJob.started_at.is_(None),
                        TranscodeJob.queued_at < cutoff,
                    ),
                ),
            )
            .order_by(TranscodeJob.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )

    recovered_ids: list[int] = []
    for job in stale_jobs:
        material = db.scalar(
            select(Material)
            .where(Material.id == job.material_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        msg = (
            "转码进程心跳超过 10 分钟未更新，已重新排队"
            if job.attempt < MAX_TRANSCODE_ATTEMPTS
            else "转码进程心跳超过 10 分钟未更新，已达最大重试次数"
        )
        _apply_failure_transition(job, material, error_message=msg, now=current_time)
        recovered_ids.append(job.id)
        logger.warning(
            "Recovered stale transcode job id=%s material_id=%s attempt=%s -> job_status=%s",
            job.id,
            job.material_id,
            job.attempt,
            job.status,
        )

    db.commit()
    return recovered_ids


def cleanup_orphan_staging_dirs(db: Session, *, hls_dir: Path) -> int:
    """Remove leftover `.tmp_*` staging directories if no transcode job is currently running."""
    running_count = int(
        db.scalar(select(func.count(TranscodeJob.id)).where(TranscodeJob.status == "running")) or 0
    )
    if running_count > 0 or not hls_dir.is_dir():
        return 0

    removed = 0
    for course_entry in list(hls_dir.iterdir()):
        if not course_entry.is_dir():
            continue
        if course_entry.name.startswith(_STAGING_DIR_PREFIX):
            if _safe_rmtree(course_entry):
                removed += 1
            continue
        for child in list(course_entry.iterdir()):
            if child.is_dir() and child.name.startswith(_STAGING_DIR_PREFIX):
                if _safe_rmtree(child):
                    removed += 1
    return removed


def claim_next_job(
    db: Session,
    *,
    now: datetime | None = None,
) -> ClaimedJob | None:
    """Claim at most one queued job using FOR UPDATE SKIP LOCKED while respecting single-running limit."""
    current_time = _ensure_utc(now if now is not None else utc_now())

    # Respect global single-running constraint (R-15, transcode_one_running)
    already_running = db.scalar(
        select(TranscodeJob.id).where(TranscodeJob.status == "running").limit(1)
    )
    if already_running is not None:
        return None

    while True:
        job = db.scalar(
            select(TranscodeJob)
            .where(TranscodeJob.status == "queued")
            .order_by(TranscodeJob.queued_at.asc(), TranscodeJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if job is None:
            db.rollback()
            return None

        material = db.scalar(
            select(Material)
            .where(Material.id == job.material_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        # Defensive validation against inconsistent rows
        invalid_reason: str | None = None
        if material is None:
            invalid_reason = "关联资料不存在"
        elif material.type != "video":
            invalid_reason = "非视频资料无法转码"
        elif material.status != "queued":
            invalid_reason = f"资料状态异常（{material.status}），无法开始转码"
        elif not material.source_path:
            invalid_reason = "原片路径为空，无法转码"
        elif material.duration_sec is None or material.duration_sec <= Decimal("0"):
            invalid_reason = "原片时长无效，无法转码"
        elif job.attempt >= MAX_TRANSCODE_ATTEMPTS:
            invalid_reason = "已达到最大重试次数"

        if invalid_reason is not None:
            job.status = "failed"
            job.error = invalid_reason
            job.finished_at = current_time
            if material is not None and material.status in {"queued", "transcoding"}:
                material.status = "failed"
                material.updated_at = current_time
            db.commit()
            logger.error(
                "Marked invalid transcode job id=%s failed: %s",
                job.id,
                invalid_reason,
            )
            continue

        assert material is not None and material.source_path is not None and material.duration_sec is not None

        job.attempt += 1
        job.status = "running"
        job.started_at = current_time
        job.heartbeat_at = current_time
        job.finished_at = None
        material.status = "transcoding"
        material.updated_at = current_time

        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if _is_one_running_conflict(exc):
                return None
            raise

        return ClaimedJob(
            job_id=job.id,
            material_id=material.id,
            course_id=material.course_id,
            source_path=material.source_path,
            duration_sec=material.duration_sec,
            attempt=job.attempt,
        )


def touch_job_heartbeat(
    session_factory: sessionmaker[Session],
    *,
    job_id: int,
    now_fn: ClockFn = utc_now,
) -> bool:
    """Update transcode_jobs.heartbeat_at for an active running job."""
    current_time = _ensure_utc(now_fn())
    with session_factory() as db:
        result = db.execute(
            update(TranscodeJob)
            .where(TranscodeJob.id == job_id, TranscodeJob.status == "running")
            .values(heartbeat_at=current_time)
        )
        db.commit()
        return bool(result.rowcount and result.rowcount > 0)


def _drain_stream_bounded(stream: object, chunks: list[bytes], limit_bytes: int) -> None:
    """Drain subprocess stderr in a background thread so pipe buffers never deadlock."""
    captured = 0
    read_fn = getattr(stream, "read", None)
    if read_fn is None:
        return
    try:
        while True:
            data = read_fn(4096)
            if not data:
                break
            if captured < limit_bytes:
                remaining = limit_bytes - captured
                chunks.append(data[:remaining])
                captured += len(data[:remaining])
    except OSError:
        pass


def run_ffmpeg_transcode(
    *,
    src_path: Path,
    output_dir: Path,
    key_info_path: Path,
    ffmpeg_dir: Path | None,
    heartbeat_interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC,
    on_heartbeat: HeartbeatCallback | None = None,
) -> None:
    """Execute the two-rendition encrypted HLS FFmpeg job with low CPU priority and heartbeats."""
    base_cmd = build_hls_transcode_command(
        src_path,
        output_dir,
        key_info_path,
        ffmpeg_dir=ffmpeg_dir,
    )
    cmd, popen_extra = build_low_priority_popen_args(base_cmd)
    interval = max(0.05, float(heartbeat_interval_sec))

    stderr_chunks: list[bytes] = []
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        **popen_extra,
    )

    reader_thread: threading.Thread | None = None
    if proc.stderr is not None:
        reader_thread = threading.Thread(
            target=_drain_stream_bounded,
            args=(proc.stderr, stderr_chunks, _MAX_STDERR_CAPTURE_BYTES),
            daemon=True,
        )
        reader_thread.start()

    try:
        while True:
            try:
                returncode = proc.wait(timeout=interval)
                break
            except subprocess.TimeoutExpired:
                if on_heartbeat is not None:
                    on_heartbeat()
    except BaseException:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        raise
    finally:
        if reader_thread is not None:
            reader_thread.join(timeout=5)
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass

    if returncode != 0:
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        detail = f"ffmpeg 退出码 {returncode}"
        if stderr_text:
            detail = f"{detail}: {stderr_text}"
        raise FFmpegTranscodeError(detail)


def _record_job_failure(
    session_factory: sessionmaker[Session],
    *,
    job_id: int,
    material_id: int,
    error_message: str,
    now: datetime,
) -> str:
    """Persist transcode failure/retry transition in a single DB transaction."""
    with session_factory() as db:
        job = db.scalar(
            select(TranscodeJob)
            .where(TranscodeJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        material = db.scalar(
            select(Material)
            .where(Material.id == material_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            db.rollback()
            return "missing"

        _apply_failure_transition(job, material, error_message=error_message, now=now)
        final_status = job.status
        db.commit()
        return final_status


def _finalize_job_success(
    session_factory: sessionmaker[Session],
    *,
    job_id: int,
    material_id: int,
    hls_rel_dir: str,
    hls_key_enc: bytes,
    now: datetime,
) -> bool:
    """Commit successful transcode state to materials + transcode_jobs atomically."""
    with session_factory() as db:
        job = db.scalar(
            select(TranscodeJob)
            .where(TranscodeJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        material = db.scalar(
            select(Material)
            .where(Material.id == material_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None or material is None or job.status != "running":
            db.rollback()
            return False

        material.hls_dir = hls_rel_dir
        material.hls_key_enc = hls_key_enc
        material.status = "ready"
        material.updated_at = now

        job.status = "done"
        job.finished_at = now
        job.heartbeat_at = now
        job.error = None
        db.commit()
        return True


def process_claimed_job(
    session_factory: sessionmaker[Session],
    *,
    settings: Settings,
    claimed: ClaimedJob,
    heartbeat_interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC,
    now_fn: ClockFn = utc_now,
) -> bool:
    """Transcode one claimed job, verify HLS output, atomically publish to HLS_DIR, and update DB.

    Returns True on success, False on failure (after recording retry or failed status).
    Plaintext key files are created strictly outside HLS_DIR and unconditionally removed in `finally`.
    """
    key_bytes, iv_hex = generate_hls_key_and_iv()
    key_hex = key_bytes.hex()
    key_tmp_dir: Path | None = None
    staging_dir: Path | None = None
    final_dir: Path | None = None
    moved_to_final = False

    try:
        src_path = resolve_source_path(settings.upload_dir, claimed.source_path)
        if not src_path.is_file():
            raise FileNotFoundError(f"原片文件不存在: {claimed.source_path}")

        key_tmp_dir = Path(tempfile.mkdtemp(prefix="wl_hls_key_"))
        _, key_info_path = write_hls_key_info(
            key_tmp_dir,
            material_id=claimed.material_id,
            key_bytes=key_bytes,
            iv_hex=iv_hex,
        )

        staging_parent = settings.hls_dir / str(claimed.course_id)
        staging_dir = staging_parent / f"{_STAGING_DIR_PREFIX}{uuid.uuid4().hex}"
        for rendition in HLS_RENDITIONS:
            (staging_dir / rendition).mkdir(parents=True, exist_ok=True)

        logger.info(
            "Starting transcode job_id=%s material_id=%s course_id=%s attempt=%s",
            claimed.job_id,
            claimed.material_id,
            claimed.course_id,
            claimed.attempt,
        )

        def _heartbeat() -> None:
            touch_job_heartbeat(session_factory, job_id=claimed.job_id, now_fn=now_fn)

        run_ffmpeg_transcode(
            src_path=src_path,
            output_dir=staging_dir,
            key_info_path=key_info_path,
            ffmpeg_dir=settings.ffmpeg_dir,
            heartbeat_interval_sec=heartbeat_interval_sec,
            on_heartbeat=_heartbeat,
        )

        # Delete plaintext key material from disk immediately once FFmpeg finishes
        _safe_rmtree(key_tmp_dir)
        key_tmp_dir = None

        verify_hls_output(
            staging_dir,
            expected_duration_sec=claimed.duration_sec,
            material_id=claimed.material_id,
            forbidden_secrets=(key_hex,),
        )

        enc_key = encrypt_bytes(key_bytes, settings.data_enc_key_bytes)
        rand_segment = secrets.token_hex(16)
        hls_rel_dir = f"{claimed.course_id}/{rand_segment}"
        final_dir = staging_parent / rand_segment

        # Atomic rename on the same filesystem (staging_dir is under HLS_DIR/{course_id})
        staging_dir.rename(final_dir)
        moved_to_final = True
        staging_dir = None

        done_now = _ensure_utc(now_fn())
        committed = _finalize_job_success(
            session_factory,
            job_id=claimed.job_id,
            material_id=claimed.material_id,
            hls_rel_dir=hls_rel_dir,
            hls_key_enc=enc_key,
            now=done_now,
        )
        if not committed:
            _safe_rmtree(final_dir)
            logger.warning(
                "Transcode job_id=%s finished but DB row was no longer running; discarded output",
                claimed.job_id,
            )
            return False

        logger.info(
            "Completed transcode job_id=%s material_id=%s hls_dir=%s",
            claimed.job_id,
            claimed.material_id,
            hls_rel_dir,
        )
        return True
    except Exception as exc:
        if moved_to_final and final_dir is not None:
            _safe_rmtree(final_dir)
        secrets_to_redact = [key_hex]
        if key_tmp_dir is not None:
            secrets_to_redact.append(str(key_tmp_dir))
            secrets_to_redact.append(key_tmp_dir.as_posix())
        safe_error = sanitize_transcode_error(
            str(exc) or type(exc).__name__,
            secrets_to_redact=secrets_to_redact,
        )
        fail_now = _ensure_utc(now_fn())
        final_status = _record_job_failure(
            session_factory,
            job_id=claimed.job_id,
            material_id=claimed.material_id,
            error_message=safe_error,
            now=fail_now,
        )
        logger.error(
            "Transcode failed job_id=%s material_id=%s attempt=%s -> status=%s error=%s",
            claimed.job_id,
            claimed.material_id,
            claimed.attempt,
            final_status,
            safe_error,
        )
        return False
    finally:
        _safe_rmtree(key_tmp_dir)
        _safe_rmtree(staging_dir)


def run_once(
    session_factory: sessionmaker[Session],
    *,
    settings: Settings,
    heartbeat_interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC,
    now_fn: ClockFn = utc_now,
) -> bool:
    """Recover stale jobs, claim at most one queued job, and process it.

    Returns True if a job was claimed and completed successfully, False otherwise.
    """
    with session_factory() as db:
        recover_stale_jobs(db, now=now_fn())
        cleanup_orphan_staging_dirs(db, hls_dir=settings.hls_dir)
        claimed = claim_next_job(db, now=now_fn())

    if claimed is None:
        logger.info("No queued transcode jobs available.")
        return False

    return process_claimed_job(
        session_factory,
        settings=settings,
        claimed=claimed,
        heartbeat_interval_sec=heartbeat_interval_sec,
        now_fn=now_fn,
    )


def run_until(
    session_factory: sessionmaker[Session],
    *,
    settings: Settings,
    until_hhmm: str = DEFAULT_UNTIL_HHMM,
    poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
    heartbeat_interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC,
    now_fn: ClockFn = utc_now,
    sleep_fn: SleepFn = time.sleep,
    stop_event: threading.Event | None = None,
) -> int:
    """Loop claiming jobs until the Asia/Shanghai cutoff time (R-15).

    Stops claiming new jobs once cutoff is reached or stop_event is set,
    while allowing any already-running job to finish cleanly.
    Returns the number of jobs processed (succeeded or failed).
    """
    start_utc = _ensure_utc(now_fn())
    cutoff_utc = compute_until_cutoff(start_utc, until_hhmm)
    logger.info(
        "Transcode worker started; cutoff=%s (Asia/Shanghai %s)",
        cutoff_utc.isoformat(),
        cutoff_utc.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    )

    with session_factory() as db:
        recover_stale_jobs(db, now=start_utc)
        cleanup_orphan_staging_dirs(db, hls_dir=settings.hls_dir)

    processed = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            break

        current_utc = _ensure_utc(now_fn())
        if current_utc >= cutoff_utc:
            break

        with session_factory() as db:
            claimed = claim_next_job(db, now=current_utc)

        if claimed is not None:
            process_claimed_job(
                session_factory,
                settings=settings,
                claimed=claimed,
                heartbeat_interval_sec=heartbeat_interval_sec,
                now_fn=now_fn,
            )
            processed += 1
            continue

        remaining = (cutoff_utc - _ensure_utc(now_fn())).total_seconds()
        if remaining <= 0:
            break
        wait_sec = min(max(0.05, float(poll_interval_sec)), remaining)
        if stop_event is not None:
            stop_event.wait(wait_sec)
        else:
            sleep_fn(wait_sec)

    logger.info("Transcode worker exiting cleanly; processed=%s", processed)
    return processed


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m worker.transcode",
        description="Nightly encrypted HLS transcoding worker (R-15, R-16)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="Process at most one queued transcode job and exit",
    )
    mode.add_argument(
        "--until",
        type=str,
        default=None,
        metavar="HH:MM",
        help="Stop claiming new jobs after HH:MM Asia/Shanghai (default: 07:00)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SEC,
        help="Seconds to sleep when queue is empty in --until mode (default: 10)",
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=float,
        default=DEFAULT_HEARTBEAT_INTERVAL_SEC,
        help="Seconds between heartbeat_at updates while FFmpeg runs (default: 30)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    until_value = args.until or DEFAULT_UNTIL_HHMM
    if not args.once:
        try:
            parse_hhmm(until_value)
        except ValueError as exc:
            parser.error(str(exc))

    settings = load_settings()
    engine = create_db_engine(settings.sqlalchemy_database_url)
    session_factory = create_session_factory(engine)

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s; will stop after current job finishes.", signum)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    try:
        if args.once:
            run_once(
                session_factory,
                settings=settings,
                heartbeat_interval_sec=args.heartbeat_interval,
            )
        else:
            run_until(
                session_factory,
                settings=settings,
                until_hhmm=until_value,
                poll_interval_sec=args.poll_interval,
                heartbeat_interval_sec=args.heartbeat_interval,
                stop_event=stop_event,
            )
    finally:
        engine.dispose()

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
