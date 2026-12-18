"""T-09 tests: chunked video upload, disk-space guard (R-17), ffprobe duration/format validation (R-14), idempotency, and 48h cleanup."""

from __future__ import annotations

import subprocess
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import AuditLog, Course, CourseCategory, Material, TranscodeJob, Upload
from app.seed import DEMO_ADMIN_PASSWORD, seed_demo_data
from app.services import uploads as uploads_service
from app.services.media import VideoProbeResult, resolve_ffmpeg_path
from app.services.uploads import (
    MAX_UPLOAD_SIZE_BYTES,
    cleanup_expired_uploads,
    original_file_path,
    upload_tmp_dir,
)

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _test_settings(upload_dir: Path) -> Settings:
    return replace(
        get_settings(),
        app_env="dev",
        database_url=TEST_DB_URL,
        cookie_secure=False,
        upload_dir=upload_dir,
        min_free_gb=15,
    )


def _generate_mp4(dest: Path, *, duration_sec: int, size: str = "64x64", fps: int = 1) -> Path:
    ffmpeg_bin = resolve_ffmpeg_path(get_settings().ffmpeg_dir)
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=s={size}:r={fps}:d={duration_sec}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"ffmpeg failed: {proc.stderr}"
    return dest


def _generate_audio_only_mp4(dest: Path, *, duration_sec: int = 3) -> Path:
    ffmpeg_bin = resolve_ffmpeg_path(get_settings().ffmpeg_dir)
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration_sec}",
        "-c:a",
        "aac",
        str(dest),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"ffmpeg audio-only failed: {proc.stderr}"
    return dest


@pytest.fixture(scope="module")
def migrated_test_db() -> str:
    run_migrations(database_url=TEST_DB_URL)
    return TEST_DB_URL


@pytest.fixture(scope="module")
def sample_videos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    media_dir = tmp_path_factory.mktemp("t09_media")
    return {
        "short": _generate_mp4(media_dir / "short_5s.mp4", duration_sec=5, size="160x90", fps=5),
        "exact_1800": _generate_mp4(media_dir / "exact_1800s.mp4", duration_sec=1800),
        "over_1801": _generate_mp4(media_dir / "over_1801s.mp4", duration_sec=1801),
        "audio_only": _generate_audio_only_mp4(media_dir / "audio_only.mp4", duration_sec=3),
    }


@pytest.fixture()
def demo_env(migrated_test_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = _test_settings(tmp_path / "uploads")
    seed_demo_data(settings, reset=True)
    # Default plenty of free disk space (100 GiB) unless overridden in specific storage tests
    monkeypatch.setattr(uploads_service, "get_free_bytes", lambda _path: 100 * 1024**3)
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
):
    res = client.post(
        "/api/auth/admin/login",
        json={"username": username, "password": password},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text
    return res


def _get_demo_course_and_category(app) -> tuple[int, int]:
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.name == "演示课"))
        assert course is not None
        cat = db.scalar(
            select(CourseCategory).where(
                CourseCategory.course_id == course.id,
                CourseCategory.name == "滑行技术",
            )
        )
        assert cat is not None
        return course.id, cat.id


def _upload_single_chunk(
    client: TestClient,
    *,
    course_id: int,
    category_id: int,
    title: str,
    filename: str,
    data: bytes,
) -> str:
    create_res = client.post(
        "/api/admin/uploads",
        json={
            "course_id": course_id,
            "category_id": category_id,
            "title": title,
            "filename": filename,
            "size_bytes": len(data),
        },
        headers=CSRF_HEADERS,
    )
    assert create_res.status_code == 201, create_res.text
    upload_id = create_res.json()["id"]
    assert create_res.json()["received"] == []

    chunk_res = client.put(
        f"/api/admin/uploads/{upload_id}/chunks/0",
        content=data,
        headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
    )
    assert chunk_res.status_code == 200, chunk_res.text
    assert chunk_res.json()["received_count"] == 1
    return upload_id


def test_duration_1800s_passes_and_1801s_rejected_with_file_deleted(
    demo_env, sample_videos: dict[str, Path]
) -> None:
    """Required test: exact 1800.0s passes; 1801s returns VIDEO_TOO_LONG and deletes merged file."""
    app, _clock, settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    with TestClient(app) as client:
        _admin_login(client)

        # 1. Exact 1800.0 seconds passes (R-14 boundary)
        ok_bytes = sample_videos["exact_1800"].read_bytes()
        ok_uid = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="刚好三十分钟视频",
            filename="EXACT_1800.MP4",
            data=ok_bytes,
        )
        complete_ok = client.post(f"/api/admin/uploads/{ok_uid}/complete", headers=CSRF_HEADERS)
        assert complete_ok.status_code == 200, complete_ok.text
        ok_body = complete_ok.json()
        assert ok_body["duration_sec"] == 1800.0
        material_id = ok_body["material_id"]

        ok_orig = original_file_path(settings.upload_dir, course_id, uuid.UUID(ok_uid))
        assert ok_orig.is_file()
        assert ok_orig.read_bytes() == ok_bytes
        assert not upload_tmp_dir(settings.upload_dir, uuid.UUID(ok_uid)).exists()

        with _db_session(app) as db:
            mat = db.scalar(select(Material).where(Material.id == material_id))
            assert mat is not None
            assert mat.type == "video"
            assert mat.status == "queued"
            assert mat.duration_sec == Decimal("1800.000")
            assert mat.source_path == f"originals/{course_id}/{ok_uid}.mp4"

            job = db.scalar(select(TranscodeJob).where(TranscodeJob.material_id == material_id))
            assert job is not None
            assert job.status == "queued"
            assert job.attempt == 0

            audit = db.scalar(
                select(AuditLog).where(
                    AuditLog.action == "material.create",
                    AuditLog.target_type == "material",
                    AuditLog.target_id == str(material_id),
                )
            )
            assert audit is not None
            assert audit.detail["title"] == "刚好三十分钟视频"

        # 2. 1801 seconds is rejected and merged file is deleted
        long_bytes = sample_videos["over_1801"].read_bytes()
        long_uid = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="超时一秒视频",
            filename="over_1801.mp4",
            data=long_bytes,
        )
        complete_long = client.post(
            f"/api/admin/uploads/{long_uid}/complete", headers=CSRF_HEADERS
        )
        assert complete_long.status_code == 422, complete_long.text
        err = complete_long.json()["error"]
        assert err["code"] == "VIDEO_TOO_LONG"
        assert err["details"]["duration_sec"] == 1801.0

        long_orig = original_file_path(settings.upload_dir, course_id, uuid.UUID(long_uid))
        assert not long_orig.exists()
        assert not upload_tmp_dir(settings.upload_dir, uuid.UUID(long_uid)).exists()

        status_res = client.get(f"/api/admin/uploads/{long_uid}")
        assert status_res.status_code == 200
        assert status_res.json()["status"] == "rejected"
        assert status_res.json()["reject_code"] == "VIDEO_TOO_LONG"
        assert status_res.json()["material_id"] is None

        # Rejected upload cannot be completed or receive more chunks
        retry_complete = client.post(
            f"/api/admin/uploads/{long_uid}/complete", headers=CSRF_HEADERS
        )
        assert retry_complete.status_code == 409
        assert retry_complete.json()["error"]["code"] == "INVALID_STATE"


def test_duration_1800_001s_rejected(
    demo_env, sample_videos: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fractional duration strictly above 1800.0s (1800.001s) must also be rejected."""
    app, _clock, settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    monkeypatch.setattr(
        uploads_service,
        "probe_video",
        lambda _path, **_kw: VideoProbeResult(
            duration_sec=Decimal("1800.001"),
            format_name="mov,mp4,m4a,3gp,3g2,mj2",
            video_codec="h264",
            width=320,
            height=180,
        ),
    )

    with TestClient(app) as client:
        _admin_login(client)
        uid = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="超一毫秒视频",
            filename="slightly_over.mp4",
            data=sample_videos["short"].read_bytes(),
        )
        res = client.post(f"/api/admin/uploads/{uid}/complete", headers=CSRF_HEADERS)
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "VIDEO_TOO_LONG"
        assert not original_file_path(settings.upload_dir, course_id, uuid.UUID(uid)).exists()


def test_missing_chunk_fails_then_reupload_succeeds_and_disk_source_of_truth(
    demo_env, sample_videos: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Required test: missing chunk causes complete to fail; re-uploading missing chunk succeeds."""
    app, _clock, settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    raw_bytes = sample_videos["short"].read_bytes()
    # Force 3 chunks regardless of small test video size
    chunk_size = (len(raw_bytes) // 3) + 1
    assert chunk_size * 2 < len(raw_bytes) <= chunk_size * 3
    monkeypatch.setattr(uploads_service, "DEFAULT_CHUNK_SIZE", chunk_size)

    chunks = [
        raw_bytes[0:chunk_size],
        raw_bytes[chunk_size : chunk_size * 2],
        raw_bytes[chunk_size * 2 :],
    ]
    assert b"".join(chunks) == raw_bytes

    with TestClient(app) as client:
        _admin_login(client)
        create_res = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "分片断点续传测试",
                "filename": "multi.mp4",
                "size_bytes": len(raw_bytes),
            },
            headers=CSRF_HEADERS,
        )
        assert create_res.status_code == 201
        upload_id = create_res.json()["id"]
        assert create_res.json()["chunk_size"] == chunk_size

        # Upload chunk 0 and chunk 2, skip chunk 1
        r0 = client.put(
            f"/api/admin/uploads/{upload_id}/chunks/0",
            content=chunks[0],
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert r0.status_code == 200 and r0.json() == {"received_count": 1}

        r2 = client.put(
            f"/api/admin/uploads/{upload_id}/chunks/2",
            content=chunks[2],
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert r2.status_code == 200 and r2.json() == {"received_count": 2}

        # Plant a leftover .tmp file to verify GET ignores temp files and derives received from .part only
        tmp_dir = upload_tmp_dir(settings.upload_dir, uuid.UUID(upload_id))
        (tmp_dir / "1.part.tmp.abandoned").write_bytes(b"partial")

        status_res = client.get(f"/api/admin/uploads/{upload_id}")
        assert status_res.status_code == 200
        assert status_res.json()["status"] == "uploading"
        assert status_res.json()["received"] == [0, 2]

        # Complete fails while chunk 1 is missing, without rejecting the upload
        fail_res = client.post(f"/api/admin/uploads/{upload_id}/complete", headers=CSRF_HEADERS)
        assert fail_res.status_code == 400
        assert fail_res.json()["error"]["code"] == "VALIDATION_FAILED"
        assert fail_res.json()["error"]["details"]["missing_chunks"] == [1]

        # Re-uploading chunk 0 is idempotent
        r0_again = client.put(
            f"/api/admin/uploads/{upload_id}/chunks/0",
            content=chunks[0],
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert r0_again.status_code == 200 and r0_again.json() == {"received_count": 2}

        # Upload missing chunk 1
        r1 = client.put(
            f"/api/admin/uploads/{upload_id}/chunks/1",
            content=chunks[1],
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert r1.status_code == 200 and r1.json() == {"received_count": 3}

        status_full = client.get(f"/api/admin/uploads/{upload_id}")
        assert status_full.json()["received"] == [0, 1, 2]

        # Now complete succeeds!
        ok_res = client.post(f"/api/admin/uploads/{upload_id}/complete", headers=CSRF_HEADERS)
        assert ok_res.status_code == 200, ok_res.text
        assert ok_res.json()["duration_sec"] == 5.0

        orig = original_file_path(settings.upload_dir, course_id, uuid.UUID(upload_id))
        assert orig.is_file()
        assert orig.read_bytes() == raw_bytes
        assert not tmp_dir.exists()


def test_text_file_renamed_to_mp4_and_audio_only_mp4_return_video_invalid(
    demo_env, sample_videos: dict[str, Path]
) -> None:
    """Required test: text file renamed to .mp4 (and audio-only mp4) return VIDEO_INVALID and delete files."""
    app, _clock, settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    with TestClient(app) as client:
        _admin_login(client)

        # 1. Plain text renamed to .mp4
        fake_uid = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="伪装视频文本",
            filename="not_a_video.mp4",
            data=b"hello world this is plain text masquerading as mp4\n" * 20,
        )
        res = client.post(f"/api/admin/uploads/{fake_uid}/complete", headers=CSRF_HEADERS)
        assert res.status_code == 422, res.text
        assert res.json()["error"]["code"] == "VIDEO_INVALID"
        assert not original_file_path(settings.upload_dir, course_id, uuid.UUID(fake_uid)).exists()
        assert not upload_tmp_dir(settings.upload_dir, uuid.UUID(fake_uid)).exists()

        status_res = client.get(f"/api/admin/uploads/{fake_uid}")
        assert status_res.json()["status"] == "rejected"
        assert status_res.json()["reject_code"] == "VIDEO_INVALID"

        # 2. Valid MP4 container with audio only (no video stream)
        audio_uid = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="纯音频假视频",
            filename="audio_only.mp4",
            data=sample_videos["audio_only"].read_bytes(),
        )
        audio_res = client.post(f"/api/admin/uploads/{audio_uid}/complete", headers=CSRF_HEADERS)
        assert audio_res.status_code == 422, audio_res.text
        assert audio_res.json()["error"]["code"] == "VIDEO_INVALID"
        assert not original_file_path(settings.upload_dir, course_id, uuid.UUID(audio_uid)).exists()


def test_storage_low_guard_r17(demo_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Required test: mocked low disk space returns 507 STORAGE_LOW per R-17 boundary."""
    app, _clock, _settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    size_bytes = 1 * 1024**3  # 1 GiB -> 2 * size_bytes = 2 GiB
    min_free = 15 * 1024**3

    with TestClient(app) as client:
        _admin_login(client)

        # Exactly at boundary: free - 2*size == 15 GiB (must be strictly > 15 GiB) -> 507 STORAGE_LOW
        monkeypatch.setattr(
            uploads_service, "get_free_bytes", lambda _path: min_free + 2 * size_bytes
        )
        low_res = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "空间不足测试",
                "filename": "big.mp4",
                "size_bytes": size_bytes,
            },
            headers=CSRF_HEADERS,
        )
        assert low_res.status_code == 507, low_res.text
        assert low_res.json()["error"]["code"] == "STORAGE_LOW"

        # 1 byte above boundary: free - 2*size == 15 GiB + 1 -> 201 Created
        monkeypatch.setattr(
            uploads_service, "get_free_bytes", lambda _path: min_free + 2 * size_bytes + 1
        )
        ok_res = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "空间刚好足够测试",
                "filename": "big.mp4",
                "size_bytes": size_bytes,
            },
            headers=CSRF_HEADERS,
        )
        assert ok_res.status_code == 201, ok_res.text


def test_idempotent_complete_returns_same_material_without_requeue(
    demo_env, sample_videos: dict[str, Path]
) -> None:
    """Calling complete twice returns the exact same material_id and does not create duplicate jobs."""
    app, _clock, _settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    with TestClient(app) as client:
        _admin_login(client)
        uid = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="幂等完成测试",
            filename="idem.mp4",
            data=sample_videos["short"].read_bytes(),
        )

        first = client.post(f"/api/admin/uploads/{uid}/complete", headers=CSRF_HEADERS)
        assert first.status_code == 200, first.text
        second = client.post(f"/api/admin/uploads/{uid}/complete", headers=CSRF_HEADERS)
        assert second.status_code == 200, second.text
        assert second.json() == first.json()

        material_id = first.json()["material_id"]
        with _db_session(app) as db:
            job_count = db.scalar(
                select(func.count(TranscodeJob.id)).where(
                    TranscodeJob.material_id == material_id
                )
            )
            audit_count = db.scalar(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == "material.create",
                    AuditLog.target_id == str(material_id),
                )
            )
            assert job_count == 1
            assert audit_count == 1

        # Uploading a chunk after completion is rejected with 409 INVALID_STATE
        late_chunk = client.put(
            f"/api/admin/uploads/{uid}/chunks/0",
            content=sample_videos["short"].read_bytes(),
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert late_chunk.status_code == 409
        assert late_chunk.json()["error"]["code"] == "INVALID_STATE"


def test_cleanup_expired_uploads_after_48h(demo_env) -> None:
    """Incomplete uploads older than 48 hours are marked expired and their temp dirs deleted."""
    app, clock, settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    with TestClient(app) as client:
        _admin_login(client)

        # Upload A created at T0
        uid_a = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="过期未完成",
            filename="old.mp4",
            data=b"a" * 4096,
        )
        tmp_a = upload_tmp_dir(settings.upload_dir, uuid.UUID(uid_a))
        assert tmp_a.is_dir()

        # Upload B created 2 hours later
        clock.advance(hours=2)
        uid_b = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="仍在有效期内",
            filename="fresh.mp4",
            data=b"b" * 4096,
        )
        tmp_b = upload_tmp_dir(settings.upload_dir, uuid.UUID(uid_b))
        assert tmp_b.is_dir()

        # Advance to T0 + 48h + 1s (46h + 1s after B)
        clock.advance(hours=46, seconds=1)
        with _db_session(app) as db:
            res = cleanup_expired_uploads(
                db,
                upload_dir=settings.upload_dir,
                now=clock.now(),
            )

        assert uuid.UUID(uid_a) in res.expired_upload_ids
        assert uuid.UUID(uid_b) not in res.expired_upload_ids
        assert res.removed_dirs >= 1
        assert not tmp_a.exists()
        assert tmp_b.is_dir()

        with _db_session(app) as db:
            up_a = db.scalar(select(Upload).where(Upload.id == uuid.UUID(uid_a)))
            up_b = db.scalar(select(Upload).where(Upload.id == uuid.UUID(uid_b)))
            assert up_a is not None and up_a.status == "expired"
            assert up_b is not None and up_b.status == "uploading"

        # Re-authenticate after advancing 48h (admin session TTL is 8h per R-07)
        _admin_login(client)

        # Expired upload cannot be completed
        complete_a = client.post(f"/api/admin/uploads/{uid_a}/complete", headers=CSRF_HEADERS)
        assert complete_a.status_code == 409
        assert complete_a.json()["error"]["code"] == "INVALID_STATE"


def test_validation_security_and_rbac_rules(demo_env, sample_videos: dict[str, Path]) -> None:
    """Validate R-13 inactive category, R-14 extension, 8GB cap, chunk size mismatch, path safety, and RBAC."""
    app, _clock, settings = demo_env
    course_id, category_id = _get_demo_course_and_category(app)

    # Create a deactivated category and another course's category
    with _db_session(app) as db:
        inactive_cat = CourseCategory(
            course_id=course_id, name="停用类别", sort=99, active=False
        )
        other_course = Course(name="另一门课", sort=99)
        db.add_all([inactive_cat, other_course])
        db.flush()
        other_cat = CourseCategory(
            course_id=other_course.id, name="他课类别", sort=1, active=True
        )
        db.add(other_cat)
        db.commit()
        inactive_cat_id = inactive_cat.id
        other_cat_id = other_cat.id

    with TestClient(app) as client:
        # Unauthenticated -> 401
        unauth = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "未登录",
                "filename": "a.mp4",
                "size_bytes": 100,
            },
            headers=CSRF_HEADERS,
        )
        assert unauth.status_code == 401

        # branch_head -> 403 FORBIDDEN
        _admin_login(client, username="demo_branch")
        forb = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "分校长越权",
                "filename": "a.mp4",
                "size_bytes": 100,
            },
            headers=CSRF_HEADERS,
        )
        assert forb.status_code == 403
        assert forb.json()["error"]["code"] == "FORBIDDEN"

        # team_lead -> 403 FORBIDDEN
        _admin_login(client, username="demo_team")
        forb_team = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "队长越权",
                "filename": "a.mp4",
                "size_bytes": 100,
            },
            headers=CSRF_HEADERS,
        )
        assert forb_team.status_code == 403
        assert forb_team.json()["error"]["code"] == "FORBIDDEN"

        # Log in as admin
        _admin_login(client)

        # Missing CSRF header -> 403 CSRF_REJECTED
        no_csrf = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "无头",
                "filename": "a.mp4",
                "size_bytes": 100,
            },
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["error"]["code"] == "CSRF_REJECTED"

        # Deactivated category -> 400 VALIDATION_FAILED (R-13)
        res_inactive = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": inactive_cat_id,
                "title": "停用类上传",
                "filename": "a.mp4",
                "size_bytes": 100,
            },
            headers=CSRF_HEADERS,
        )
        assert res_inactive.status_code == 400
        assert res_inactive.json()["error"]["code"] == "VALIDATION_FAILED"

        # Category belonging to another course -> 400 VALIDATION_FAILED
        res_other = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": other_cat_id,
                "title": "跨课类别",
                "filename": "a.mp4",
                "size_bytes": 100,
            },
            headers=CSRF_HEADERS,
        )
        assert res_other.status_code == 400
        assert res_other.json()["error"]["code"] == "VALIDATION_FAILED"

        # Non-.mp4 filename -> 400 VALIDATION_FAILED
        for bad_name in ("video.mov", "video.avi", ".mp4", "folder/"):
            res_ext = client.post(
                "/api/admin/uploads",
                json={
                    "course_id": course_id,
                    "category_id": category_id,
                    "title": "非mp4",
                    "filename": bad_name,
                    "size_bytes": 100,
                },
                headers=CSRF_HEADERS,
            )
            assert res_ext.status_code == 400, bad_name
            assert res_ext.json()["error"]["code"] == "VALIDATION_FAILED"

        # Exceeds 8 GiB -> 413 FILE_TOO_LARGE
        res_huge = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "超大文件",
                "filename": "huge.mp4",
                "size_bytes": MAX_UPLOAD_SIZE_BYTES + 1,
            },
            headers=CSRF_HEADERS,
        )
        assert res_huge.status_code == 413
        assert res_huge.json()["error"]["code"] == "FILE_TOO_LARGE"

        # Path traversal filename must NEVER escape UPLOAD_DIR/originals/{course_id}/{upload_id}.mp4
        short_bytes = sample_videos["short"].read_bytes()
        traversal_uid = _upload_single_chunk(
            client,
            course_id=course_id,
            category_id=category_id,
            title="路径穿越防护",
            filename="../../evil/../../pwn.mp4",
            data=short_bytes,
        )
        comp = client.post(f"/api/admin/uploads/{traversal_uid}/complete", headers=CSRF_HEADERS)
        assert comp.status_code == 200
        expected_dest = original_file_path(settings.upload_dir, course_id, uuid.UUID(traversal_uid))
        assert expected_dest.is_file()
        assert not (settings.upload_dir / "pwn.mp4").exists()

        # Chunk size mismatch & out-of-range chunk index
        create_res = client.post(
            "/api/admin/uploads",
            json={
                "course_id": course_id,
                "category_id": category_id,
                "title": "分片大小校验",
                "filename": "check.mp4",
                "size_bytes": 1000,
            },
            headers=CSRF_HEADERS,
        )
        assert create_res.status_code == 201
        chk_uid = create_res.json()["id"]

        bad_small = client.put(
            f"/api/admin/uploads/{chk_uid}/chunks/0",
            content=b"x" * 500,
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert bad_small.status_code == 400
        assert bad_small.json()["error"]["code"] == "VALIDATION_FAILED"

        bad_large = client.put(
            f"/api/admin/uploads/{chk_uid}/chunks/0",
            content=b"x" * 1001,
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert bad_large.status_code == 400
        assert bad_large.json()["error"]["code"] == "VALIDATION_FAILED"

        bad_idx = client.put(
            f"/api/admin/uploads/{chk_uid}/chunks/1",
            content=b"x" * 1000,
            headers={**CSRF_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert bad_idx.status_code == 400
        assert bad_idx.json()["error"]["code"] == "VALIDATION_FAILED"

        # No .part or leftover .tmp files exist after failed chunk uploads
        tmp_dir = upload_tmp_dir(settings.upload_dir, uuid.UUID(chk_uid))
        if tmp_dir.exists():
            assert list(tmp_dir.iterdir()) == []
