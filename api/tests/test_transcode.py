"""T-10 tests: nightly encrypted HLS transcoding worker, recovery, retry, AES-128 key delivery, and preview."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

# Allow importing worker.transcode when pytest runs from api/
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.config import Settings, get_settings  # noqa: E402
from app.errors import AppError, ErrorCode  # noqa: E402
from app.main import create_app  # noqa: E402
from app.migrate import run_migrations  # noqa: E402
from app.models import Course, CourseCategory, CourseTarget, Material, TranscodeJob  # noqa: E402
from app.seed import DEMO_ADMIN_PASSWORD, seed_demo_data  # noqa: E402
from app.services.crypto import decrypt_bytes  # noqa: E402
from app.services.media import (  # noqa: E402
    TranscodeVerificationError,
    build_low_priority_popen_args,
    hls_renditions_exist,
    resolve_ffmpeg_path,
    retry_failed_material_transcode,
    verify_hls_output,
)
from worker import transcode as transcode_worker  # noqa: E402

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 20, 14, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _test_settings(tmp_path: Path) -> Settings:
    return replace(
        get_settings(),
        app_env="dev",
        database_url=TEST_DB_URL,
        cookie_secure=False,
        upload_dir=tmp_path / "uploads",
        hls_dir=tmp_path / "hls",
        min_free_gb=15,
    )


def _generate_mp4(
    dest: Path,
    *,
    duration_sec: int = 8,
    size: str = "320x180",
    fps: int = 10,
    with_audio: bool = False,
) -> Path:
    ffmpeg_bin = resolve_ffmpeg_path(get_settings().ffmpeg_dir)
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=s={size}:r={fps}:d={duration_sec}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_sec}"])
    cmd.extend(["-c:v", "libx264", "-preset", "ultrafast"])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-shortest"])
    cmd.append(str(dest))
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"ffmpeg sample generation failed: {proc.stderr}"
    return dest


@pytest.fixture(scope="module")
def migrated_test_db() -> str:
    run_migrations(database_url=TEST_DB_URL)
    return TEST_DB_URL


@pytest.fixture(scope="module")
def sample_videos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    media_dir = tmp_path_factory.mktemp("t10_media")
    return {
        "silent": _generate_mp4(media_dir / "silent_8s.mp4", duration_sec=8, with_audio=False),
        "av": _generate_mp4(media_dir / "av_8s.mp4", duration_sec=8, with_audio=True),
    }


@pytest.fixture()
def demo_env(migrated_test_db: str, tmp_path: Path):
    settings = _test_settings(tmp_path)
    seed_demo_data(settings, reset=True)
    clock = FakeClock()
    test_app = create_app(settings)
    test_app.state.clock = clock.now
    yield test_app, clock, settings
    test_app.state.engine.dispose()


def _db_session(app) -> Session:
    return app.state.session_factory()


def _admin_login(
    client: TestClient,
    username: str = "demo_admin",
    password: str = DEMO_ADMIN_PASSWORD,
) -> None:
    res = client.post(
        "/api/auth/admin/login",
        json={"username": username, "password": password},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _coach_login(
    client: TestClient,
    *,
    phone: str,
    name: str,
    pin: str,
    device_id: str = "test-device",
) -> None:
    res = client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": device_id},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _enqueue_video_material(
    app,
    settings: Settings,
    sample_mp4: Path,
    *,
    title: str = "测试转码短片",
    duration_sec: Decimal = Decimal("8.000"),
    now: datetime,
) -> tuple[int, int, int]:
    """Copy a sample mp4 into UPLOAD_DIR/originals and insert a queued Material + TranscodeJob."""
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.name == "演示课"))
        assert course is not None
        category = db.scalar(
            select(CourseCategory).where(
                CourseCategory.course_id == course.id,
                CourseCategory.name == "滑行技术",
            )
        )
        assert category is not None

        rel_name = f"originals/{course.id}/{sample_mp4.stem}_{int(now.timestamp())}_{id(sample_mp4)}.mp4"
        dest = settings.upload_dir / rel_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sample_mp4, dest)

        material = Material(
            course_id=course.id,
            category_id=category.id,
            type="video",
            title=title,
            sort=10,
            status="queued",
            required_pct=95,
            min_stay_sec=30,
            duration_sec=duration_sec,
            source_path=rel_name,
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
        db.commit()
        return course.id, material.id, job.id


@pytest.mark.parametrize("video_key", ["silent", "av"])
def test_real_ffmpeg_transcode_two_renditions_and_no_plaintext_key(
    demo_env,
    sample_videos: dict[str, Path],
    video_key: str,
    caplog: pytest.LogCaptureFixture,
):
    """Real FFmpeg produces encrypted 720p & 540p HLS (both silent & audio), with zero plaintext key leakage."""
    app, clock, settings = demo_env
    course_id, material_id, job_id = _enqueue_video_material(
        app,
        settings,
        sample_videos[video_key],
        title=f"实测视频-{video_key}",
        now=clock.now(),
    )

    with caplog.at_level(logging.DEBUG, logger="worker.transcode"):
        succeeded = transcode_worker.run_once(
            app.state.session_factory,
            settings=settings,
            now_fn=clock.now,
        )
    assert succeeded is True

    with _db_session(app) as db:
        material = db.scalar(select(Material).where(Material.id == material_id))
        job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == job_id))
        assert material is not None and job is not None
        assert material.status == "ready"
        assert material.hls_dir is not None
        assert re.fullmatch(rf"{course_id}/[0-9a-f]{{32}}", material.hls_dir)
        assert material.hls_key_enc is not None
        assert job.status == "done"
        assert job.attempt == 1
        assert job.error is None
        assert job.finished_at is not None

        hls_dir = material.hls_dir
        raw_key = decrypt_bytes(material.hls_key_enc, settings.data_enc_key_bytes)
        assert len(raw_key) == 16

    # Both renditions exist and pass duration/encryption verification
    assert hls_renditions_exist(settings.hls_dir, hls_dir) is True
    out_dir = settings.hls_dir / hls_dir
    durations = verify_hls_output(
        out_dir,
        expected_duration_sec=Decimal("8.000"),
        material_id=material_id,
        forbidden_secrets=(raw_key.hex(),),
    )
    assert abs(durations["720p"] - Decimal("8.000")) <= Decimal("1.0")
    assert abs(durations["540p"] - Decimal("8.000")) <= Decimal("1.0")

    # No plaintext key files anywhere in HLS_DIR, and plaintext key never appears in playlists or logs
    all_files = [p for p in settings.hls_dir.rglob("*") if p.is_file()]
    assert all(not p.name.lower().endswith(".key") and p.name.lower() != "key.info" for p in all_files)

    key_hex = raw_key.hex()
    for rendition in ("720p", "540p"):
        m3u8_text = (out_dir / rendition / "index.m3u8").read_text(encoding="utf-8")
        assert f'URI="/api/hls/keys/{material_id}"' in m3u8_text
        assert key_hex not in m3u8_text.lower()
    assert key_hex not in caplog.text.lower()

    # Verify the first .ts segment is actually AES-128-CBC encrypted with raw_key & playlist IV
    m3u8_720 = (out_dir / "720p" / "index.m3u8").read_text(encoding="utf-8")
    iv_match = re.search(r"IV=0x([0-9a-fA-F]{32})", m3u8_720)
    assert iv_match is not None
    iv_bytes = bytes.fromhex(iv_match.group(1))
    first_ts = (out_dir / "720p" / "00000.ts").read_bytes()
    assert len(first_ts) >= 188 and len(first_ts) % 16 == 0
    decryptor = Cipher(algorithms.AES(raw_key), modes.CBC(iv_bytes)).decryptor()
    plain_first_block = decryptor.update(first_ts[:16])
    # MPEG-TS packets always begin with sync byte 0x47
    assert plain_first_block[0] == 0x47

    # Dev /hls static endpoint serves playlists & ts segments and blocks traversal / non-HLS files
    with TestClient(app) as client:
        res_m3u8 = client.get(f"/hls/{hls_dir}/720p/index.m3u8")
        assert res_m3u8.status_code == 200
        assert "#EXT-X-KEY:METHOD=AES-128" in res_m3u8.text

        res_ts = client.get(f"/hls/{hls_dir}/720p/00000.ts")
        assert res_ts.status_code == 200
        assert len(res_ts.content) == len(first_ts)

        # Path traversal and hidden files rejected
        assert client.get("/hls/../uploads/secret.txt").status_code == 404
        assert client.get(f"/hls/{hls_dir}/enc.key").status_code == 404


def test_three_failures_mark_failed_and_retry_creates_new_job(
    demo_env,
    sample_videos: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    """Required test: 3 transcode failures mark material/job failed; retry creates a new queued job."""
    app, clock, settings = demo_env
    _, material_id, original_job_id = _enqueue_video_material(
        app,
        settings,
        sample_videos["silent"],
        title="三次失败测试片",
        now=clock.now(),
    )

    real_run_ffmpeg = transcode_worker.run_ffmpeg_transcode

    def _always_fail(**kwargs):
        raise transcode_worker.FFmpegTranscodeError("模拟 ffmpeg 编解码错误")

    monkeypatch.setattr(transcode_worker, "run_ffmpeg_transcode", _always_fail)

    # Attempt 1 -> re-queued
    assert transcode_worker.run_once(app.state.session_factory, settings=settings, now_fn=clock.now) is False
    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == material_id))
        job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == original_job_id))
        assert mat is not None and job is not None
        assert mat.status == "queued"
        assert job.status == "queued"
        assert job.attempt == 1
        assert job.error and "模拟 ffmpeg 编解码错误" in job.error

    # Attempt 2 -> re-queued
    clock.advance(minutes=1)
    assert transcode_worker.run_once(app.state.session_factory, settings=settings, now_fn=clock.now) is False
    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == material_id))
        job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == original_job_id))
        assert mat is not None and job is not None
        assert mat.status == "queued"
        assert job.status == "queued"
        assert job.attempt == 2

    # Attempt 3 -> permanently failed (both job and material)
    clock.advance(minutes=1)
    assert transcode_worker.run_once(app.state.session_factory, settings=settings, now_fn=clock.now) is False
    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == material_id))
        job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == original_job_id))
        assert mat is not None and job is not None
        assert mat.status == "failed"
        assert job.status == "failed"
        assert job.attempt == 3
        assert job.finished_at is not None

    # No more automatic retries once failed
    clock.advance(minutes=1)
    assert transcode_worker.run_once(app.state.session_factory, settings=settings, now_fn=clock.now) is False

    # Retry transitions material failed -> queued and creates a brand-new job row
    clock.advance(minutes=1)
    with _db_session(app) as db:
        retried_mat, new_job = retry_failed_material_transcode(
            db,
            material_id=material_id,
            now=clock.now(),
        )
        assert retried_mat.status == "queued"
        assert new_job.id != original_job_id
        assert new_job.material_id == material_id
        assert new_job.status == "queued"
        assert new_job.attempt == 0
        assert new_job.error is None

        # Original job remains preserved as failed with attempt=3
        old_job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == original_job_id))
        assert old_job is not None and old_job.status == "failed" and old_job.attempt == 3

        # Retrying an already-queued material is rejected with 409 INVALID_STATE
        with pytest.raises(AppError) as exc_info:
            retry_failed_material_transcode(db, material_id=material_id, now=clock.now())
        assert exc_info.value.code == ErrorCode.INVALID_STATE.value

    # Restore real FFmpeg -> new job succeeds cleanly
    monkeypatch.setattr(transcode_worker, "run_ffmpeg_transcode", real_run_ffmpeg)
    clock.advance(minutes=1)
    assert transcode_worker.run_once(app.state.session_factory, settings=settings, now_fn=clock.now) is True
    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == material_id))
        job_after = db.scalar(select(TranscodeJob).where(TranscodeJob.id == new_job.id))
        assert mat is not None and job_after is not None
        assert mat.status == "ready"
        assert job_after.status == "done"
        assert job_after.attempt == 1


def test_stale_running_job_recovered_after_10_min(
    demo_env,
    sample_videos: dict[str, Path],
):
    """Required test: killed worker's running job (>10min stale heartbeat) recovers on restart."""
    app, clock, settings = demo_env
    course_id, material_id, job_id = _enqueue_video_material(
        app,
        settings,
        sample_videos["silent"],
        title="断电恢复测试片",
        now=clock.now(),
    )

    # Simulate a worker that claimed the job (attempt=1) and got SIGKILLed
    with _db_session(app) as db:
        claimed = transcode_worker.claim_next_job(db, now=clock.now())
        assert claimed is not None
        assert claimed.job_id == job_id
        assert claimed.attempt == 1

    orphan_tmp = settings.hls_dir / str(course_id) / ".tmp_deadworker"
    orphan_tmp.mkdir(parents=True, exist_ok=True)
    (orphan_tmp / "partial.ts").write_bytes(b"partial")

    # At +5 min (within 10-min TTL): job is NOT stale and no second worker may claim anything
    clock.advance(minutes=5)
    with _db_session(app) as db:
        assert transcode_worker.recover_stale_jobs(db, now=clock.now()) == []
        assert transcode_worker.claim_next_job(db, now=clock.now()) is None
    assert orphan_tmp.exists()

    # At +11 min (> 10-min TTL): restarted worker recovers job, cleans orphan staging dir, and finishes it
    clock.advance(minutes=6)
    succeeded = transcode_worker.run_once(
        app.state.session_factory,
        settings=settings,
        now_fn=clock.now,
    )
    assert succeeded is True
    assert not orphan_tmp.exists()

    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == material_id))
        job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == job_id))
        assert mat is not None and job is not None
        assert mat.status == "ready"
        assert job.status == "done"
        # attempt 1 was killed + recovered, attempt 2 completed
        assert job.attempt == 2


def test_stale_running_job_at_attempt_3_recovers_to_failed(
    demo_env,
    sample_videos: dict[str, Path],
):
    """If a killed worker was already on attempt 3, startup recovery marks both job and material failed."""
    app, clock, settings = demo_env
    _, material_id, job_id = _enqueue_video_material(
        app,
        settings,
        sample_videos["silent"],
        title="第三次断电测试片",
        now=clock.now(),
    )

    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == material_id))
        job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == job_id))
        assert mat is not None and job is not None
        mat.status = "transcoding"
        job.status = "running"
        job.attempt = 3
        job.started_at = clock.now()
        job.heartbeat_at = clock.now()
        db.commit()

    clock.advance(minutes=11)
    with _db_session(app) as db:
        recovered = transcode_worker.recover_stale_jobs(db, now=clock.now())
        assert recovered == [job_id]
        mat = db.scalar(select(Material).where(Material.id == material_id))
        job = db.scalar(select(TranscodeJob).where(TranscodeJob.id == job_id))
        assert mat is not None and job is not None
        assert mat.status == "failed"
        assert job.status == "failed"
        assert job.finished_at is not None


def test_heartbeat_updates_during_transcode(
    demo_env,
    sample_videos: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify heartbeat_at is actively updated while FFmpeg subprocess runs."""
    app, clock, settings = demo_env
    _, material_id, job_id = _enqueue_video_material(
        app,
        settings,
        sample_videos["silent"],
        title="心跳更新测试片",
        now=clock.now(),
    )

    with _db_session(app) as db:
        claimed = transcode_worker.claim_next_job(db, now=clock.now())
        assert claimed is not None
        initial_hb = db.scalar(select(TranscodeJob.heartbeat_at).where(TranscodeJob.id == job_id))
        assert initial_hb is not None

    # Use a fast 0.35s Python sleep command in place of ffmpeg to exercise real Popen heartbeat polling
    monkeypatch.setattr(
        transcode_worker,
        "build_hls_transcode_command",
        lambda *_args, **_kwargs: [sys.executable, "-c", "import time; time.sleep(0.35)"],
    )

    beats: list[datetime] = []

    def _advancing_heartbeat() -> None:
        t = clock.advance(seconds=30)
        beats.append(t)
        transcode_worker.touch_job_heartbeat(app.state.session_factory, job_id=job_id, now_fn=lambda: t)

    transcode_worker.run_ffmpeg_transcode(
        src_path=sample_videos["silent"],
        output_dir=settings.hls_dir,
        key_info_path=settings.hls_dir / "unused.info",
        ffmpeg_dir=settings.ffmpeg_dir,
        heartbeat_interval_sec=0.1,
        on_heartbeat=_advancing_heartbeat,
    )

    assert len(beats) >= 2
    with _db_session(app) as db:
        latest_hb = db.scalar(select(TranscodeJob.heartbeat_at).where(TranscodeJob.id == job_id))
        assert latest_hb is not None and latest_hb > initial_hb


def test_hls_key_access_control(
    demo_env,
    sample_videos: dict[str, Path],
):
    """Required test: unauth -> 401, non-required coach -> 404, required coach & admin -> 200 (16 bytes)."""
    app, clock, settings = demo_env
    course_id, material_id, _ = _enqueue_video_material(
        app,
        settings,
        sample_videos["silent"],
        title="权限测试视频",
        now=clock.now(),
    )

    # Transcode so material enters 'ready' with valid hls_key_enc
    assert transcode_worker.run_once(app.state.session_factory, settings=settings, now_fn=clock.now) is True

    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == material_id))
        assert mat is not None and mat.hls_key_enc is not None
        expected_key = decrypt_bytes(mat.hls_key_enc, settings.data_enc_key_bytes)
        assert len(expected_key) == 16

        # Restrict 演示课 targets to 一分校 + 单板 (matches 测试甲/测试丙, does NOT match 测试乙 who is 二分校 双板)
        db.execute(delete(CourseTarget).where(CourseTarget.course_id == course_id))
        db.add(CourseTarget(course_id=course_id, branch="一分校", team=None, board="snowboard"))
        db.commit()

    # 1. Unauthenticated -> 401 AUTH_REQUIRED
    with TestClient(app) as anon_client:
        res = anon_client.get(f"/api/hls/keys/{material_id}")
        assert res.status_code == 401
        assert res.json()["error"]["code"] == "AUTH_REQUIRED"

    # 2. Admin can access key even while video is still 'ready' (for preview before publish)
    with TestClient(app) as admin_client:
        _admin_login(admin_client, "demo_admin")
        res = admin_client.get(f"/api/hls/keys/{material_id}")
        assert res.status_code == 200
        assert res.content == expected_key
        assert len(res.content) == 16
        assert res.headers["cache-control"] == "no-store"
        assert res.headers["content-type"].startswith("application/octet-stream")

    # 3. branch_head & team_lead cannot access HLS keys -> 404 NOT_FOUND
    for username in ("demo_branch", "demo_team"):
        with TestClient(app) as scope_client:
            _admin_login(scope_client, username)
            res = scope_client.get(f"/api/hls/keys/{material_id}")
            assert res.status_code == 404
            assert res.json()["error"]["code"] == "NOT_FOUND"

    # 4. Required coach (测试甲) cannot access unpublished ('ready') video -> 404 NOT_FOUND
    with TestClient(app) as coach_a_client:
        _coach_login(coach_a_client, phone="13800000001", name="测试甲", pin="246810")
        res = coach_a_client.get(f"/api/hls/keys/{material_id}")
        assert res.status_code == 404

        # Publish the video material -> now required coach gets 200 + 16-byte key!
        with _db_session(app) as db:
            mat = db.scalar(select(Material).where(Material.id == material_id))
            assert mat is not None
            mat.status = "published"
            mat.published_at = clock.now()
            db.commit()

        res_pub = coach_a_client.get(f"/api/hls/keys/{material_id}")
        assert res_pub.status_code == 200
        assert res_pub.content == expected_key
        assert res_pub.headers["cache-control"] == "no-store"

    # 5. Non-required coach (测试乙: 二分校/双板) gets 404 NOT_FOUND
    with TestClient(app) as coach_b_client:
        _coach_login(coach_b_client, phone="13800000002", name="测试乙", pin="246810")
        res = coach_b_client.get(f"/api/hls/keys/{material_id}")
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "NOT_FOUND"

    # 6. Coach who hasn't changed initial PIN (测试丙) gets 403 PIN_CHANGE_REQUIRED (R-02)
    with TestClient(app) as coach_c_client:
        _coach_login(coach_c_client, phone="13800000003", name="测试丙", pin="135790")
        res = coach_c_client.get(f"/api/hls/keys/{material_id}")
        assert res.status_code == 403
        assert res.json()["error"]["code"] == "PIN_CHANGE_REQUIRED"

    # 7. Unpublishing the course blocks required coach (404) while admin still gets 200
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.id == course_id))
        assert course is not None
        course.published = False
        db.commit()

    with TestClient(app) as coach_a_client:
        _coach_login(coach_a_client, phone="13800000001", name="测试甲", pin="246810")
        assert coach_a_client.get(f"/api/hls/keys/{material_id}").status_code == 404

    with TestClient(app) as admin_client:
        _admin_login(admin_client, "demo_admin")
        res = admin_client.get(f"/api/hls/keys/{material_id}")
        assert res.status_code == 200
        assert res.content == expected_key


def test_admin_preview_endpoint_and_lan_quality(
    demo_env,
    sample_videos: dict[str, Path],
):
    """Preview returns 720p/540p URLs per R-18, validates quality, and rejects non-ready/doc materials."""
    app, clock, settings = demo_env
    _, material_id, _ = _enqueue_video_material(
        app,
        settings,
        sample_videos["silent"],
        title="预览接口测试视频",
        now=clock.now(),
    )

    with _db_session(app) as db:
        doc_mat = db.scalar(select(Material).where(Material.type == "doc").limit(1))
        assert doc_mat is not None
        doc_id = doc_mat.id

    with TestClient(app) as admin_client:
        _admin_login(admin_client, "demo_admin")

        # While still queued -> 409 INVALID_STATE
        res_queued = admin_client.get(f"/api/admin/materials/{material_id}/preview")
        assert res_queued.status_code == 409
        assert res_queued.json()["error"]["code"] == "INVALID_STATE"

        # Doc material -> 409 INVALID_STATE
        res_doc = admin_client.get(f"/api/admin/materials/{doc_id}/preview")
        assert res_doc.status_code == 409
        assert res_doc.json()["error"]["code"] == "INVALID_STATE"

        # Nonexistent material -> 404 NOT_FOUND
        res_missing = admin_client.get("/api/admin/materials/999999/preview")
        assert res_missing.status_code == 404

        # Transcode to ready
        assert transcode_worker.run_once(app.state.session_factory, settings=settings, now_fn=clock.now) is True

        # Explicit 540p
        res_540 = admin_client.get(f"/api/admin/materials/{material_id}/preview?quality=540p")
        assert res_540.status_code == 200
        body_540 = res_540.json()
        assert body_540["hls_url"].endswith("/540p/index.m3u8")
        assert body_540["quality"] == "540p"
        assert body_540["available_qualities"] == ["720p", "540p"]

        # Explicit 720p
        res_720 = admin_client.get(f"/api/admin/materials/{material_id}/preview?quality=720p")
        assert res_720.status_code == 200
        assert res_720.json()["hls_url"].endswith("/720p/index.m3u8")

        # Invalid quality -> 400 VALIDATION_FAILED
        res_bad = admin_client.get(f"/api/admin/materials/{material_id}/preview?quality=1080p")
        assert res_bad.status_code == 400
        assert res_bad.json()["error"]["code"] == "VALIDATION_FAILED"

        # Omitted quality: default by R-18 (LAN/loopback -> 720p, public IP -> 540p)
        res_lan = admin_client.get(
            f"/api/admin/materials/{material_id}/preview",
            headers={"X-Forwarded-For": "192.168.1.50:54321"},
        )
        assert res_lan.status_code == 200
        # TestClient peer host is 'testclient' (not 127.0.0.1), so XFF isn't trusted; check direct client test below
        # Now test with trusted 127.0.0.1 peer via TestClient(client=("127.0.0.1", 50000))
    with TestClient(app, client=("127.0.0.1", 50000)) as trusted_client:
        _admin_login(trusted_client, "demo_admin")

        res_loopback = trusted_client.get(f"/api/admin/materials/{material_id}/preview")
        assert res_loopback.status_code == 200
        assert res_loopback.json()["quality"] == "720p"

        res_wan = trusted_client.get(
            f"/api/admin/materials/{material_id}/preview",
            headers={"X-Forwarded-For": "203.0.113.10:44321"},
        )
        assert res_wan.status_code == 200
        assert res_wan.json()["quality"] == "540p"
        assert res_wan.json()["hls_url"].endswith("/540p/index.m3u8")

    # Non-admin role (branch_head) -> 403 FORBIDDEN
    with TestClient(app) as branch_client:
        _admin_login(branch_client, "demo_branch")
        res_forbid = branch_client.get(f"/api/admin/materials/{material_id}/preview")
        assert res_forbid.status_code == 403
        assert res_forbid.json()["error"]["code"] == "FORBIDDEN"


def test_verification_until_cutoff_and_priority_helpers(
    demo_env,
    sample_videos: dict[str, Path],
    tmp_path: Path,
):
    """Verify HLS output validation failures, --until HH:MM overnight cutoff math, and OS priority args."""
    # 1. Cross-platform priority wrapper
    win_cmd, win_kwargs = build_low_priority_popen_args(["ffmpeg.exe", "-version"], platform_name="nt")
    assert win_cmd == ["ffmpeg.exe", "-version"]
    assert win_kwargs["creationflags"] & 0x00004000

    posix_cmd, posix_kwargs = build_low_priority_popen_args(["ffmpeg", "-version"], platform_name="posix")
    assert ("nice" in Path(posix_cmd[0]).name and posix_cmd[1:3] == ["-n", "10"]) or (
        "preexec_fn" in posix_kwargs
    )

    # 2. --until 07:00 Asia/Shanghai cutoff calculations (UTC+8)
    # Started at 22:00 CST (14:00 UTC) -> cutoff is next day 07:00 CST (23:00 UTC)
    start_2200 = datetime(2026, 12, 20, 14, 0, 0, tzinfo=timezone.utc)
    cutoff_overnight = transcode_worker.compute_until_cutoff(start_2200, "07:00")
    assert cutoff_overnight == datetime(2026, 12, 20, 23, 0, 0, tzinfo=timezone.utc)

    # Started at 02:30 CST (18:30 UTC prev day) -> cutoff is same day 07:00 CST (23:00 UTC prev day)
    start_0230 = datetime(2026, 12, 20, 18, 30, 0, tzinfo=timezone.utc)
    cutoff_morning = transcode_worker.compute_until_cutoff(start_0230, "07:00")
    assert cutoff_morning == datetime(2026, 12, 20, 23, 0, 0, tzinfo=timezone.utc)

    # Started at 07:05 CST (23:05 UTC) -> cutoff already passed (23:00 UTC), claims 0 jobs
    start_0705 = datetime(2026, 12, 20, 23, 5, 0, tzinfo=timezone.utc)
    cutoff_passed = transcode_worker.compute_until_cutoff(start_0705, "07:00")
    assert cutoff_passed <= start_0705

    # run_until after 07:00 does NOT claim queued jobs
    app, _, settings = demo_env
    _, mat_id, _ = _enqueue_video_material(
        app,
        settings,
        sample_videos["silent"],
        title="七点后不领取",
        now=start_0705,
    )
    processed = transcode_worker.run_until(
        app.state.session_factory,
        settings=settings,
        until_hhmm="07:00",
        now_fn=lambda: start_0705,
    )
    assert processed == 0
    with _db_session(app) as db:
        assert db.scalar(select(Material.status).where(Material.id == mat_id)) == "queued"

    # 3. verify_hls_output catches duration drift > 1.0s and stray .key files
    bad_dir = tmp_path / "bad_hls"
    for r in ("720p", "540p"):
        (bad_dir / r).mkdir(parents=True, exist_ok=True)
        (bad_dir / r / "00000.ts").write_bytes(b"\x00" * 188)
        (bad_dir / r / "index.m3u8").write_text(
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="/api/hls/keys/42",IV=0x00000000000000000000000000000001\n'
            "#EXTINF:5.000,\n"
            "00000.ts\n"
            "#EXT-X-ENDLIST\n",
            encoding="utf-8",
        )
    # Within tolerance passes
    verify_hls_output(bad_dir, expected_duration_sec=Decimal("5.500"), material_id=42)
    # Drift of 1.5s fails
    with pytest.raises(TranscodeVerificationError):
        verify_hls_output(bad_dir, expected_duration_sec=Decimal("6.500"), material_id=42)
    # Stray .key file fails
    (bad_dir / "enc.key").write_bytes(b"0" * 16)
    with pytest.raises(TranscodeVerificationError):
        verify_hls_output(bad_dir, expected_duration_sec=Decimal("5.000"), material_id=42)
