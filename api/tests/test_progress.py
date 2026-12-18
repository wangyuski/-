"""T-12 tests: learning progress, R-12/R-18/R-20/R-21/R-22/R-23/R-24, and coach_course state machine."""

from __future__ import annotations

import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.migrate import run_migrations
from app.models import (
    Coach,
    CoachCourse,
    Course,
    CourseCategory,
    CourseTarget,
    Exam,
    Material,
    Progress,
    RelearnTask,
)
from app.seed import seed_demo_data
from app.services import coach_course as cc_service
from app.services.crypto import encrypt_bytes

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}


class FakeClock:
    """Mutable UTC clock injected via app.state.clock (no backdoor API parameters)."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _test_settings() -> Settings:
    return replace(
        get_settings(),
        app_env="dev",
        database_url=TEST_DB_URL,
        cookie_secure=False,
    )


@pytest.fixture(scope="module")
def migrated_test_db() -> str:
    run_migrations(database_url=TEST_DB_URL)
    return TEST_DB_URL


@pytest.fixture()
def demo_env(migrated_test_db: str):
    settings = _test_settings()
    seed_demo_data(settings, reset=True)
    clock = FakeClock()
    test_app = create_app(settings)
    test_app.state.clock = clock.now
    yield test_app, clock, settings
    test_app.state.engine.dispose()


def _db_session(app) -> Session:
    return app.state.session_factory()


def _coach_login(
    client: TestClient,
    phone: str = "13800000001",
    name: str = "测试甲",
    pin: str = "246810",
    device_id: str = "dev-progress",
) -> None:
    res = client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": device_id},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _add_published_video(
    app,
    settings: Settings,
    *,
    course_id: int,
    category_id: int,
    title: str,
    duration_sec: Decimal,
    required_pct: int = 95,
    sort: int = 10,
    now: datetime,
) -> int:
    with _db_session(app) as db:
        hls_dir = f"{course_id}/{secrets.token_hex(16)}"
        mat = Material(
            course_id=course_id,
            category_id=category_id,
            type="video",
            title=title,
            sort=sort,
            status="published",
            required_pct=required_pct,
            duration_sec=duration_sec,
            hls_dir=hls_dir,
            hls_key_enc=encrypt_bytes(secrets.token_bytes(16), settings.data_enc_key_bytes),
            published_at=now,
        )
        db.add(mat)
        db.commit()
        db.refresh(mat)
        return mat.id


def _get_demo_course_info(app) -> tuple[int, dict[str, int], list[int]]:
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.name == "演示课"))
        assert course is not None
        cats = db.scalars(
            select(CourseCategory).where(CourseCategory.course_id == course.id)
        ).all()
        mats = db.scalars(
            select(Material.id)
            .where(Material.course_id == course.id, Material.status == "published")
            .order_by(Material.sort.asc(), Material.id.asc())
        ).all()
        return course.id, {c.name: c.id for c in cats}, list(mats)


def _complete_doc(client: TestClient, clock: FakeClock, mat_id: int, wait_sec: float = 2.0) -> dict[str, Any]:
    r_open = client.post(f"/api/materials/{mat_id}/open", headers=CSRF_HEADERS)
    assert r_open.status_code == 200, r_open.text
    nonce = r_open.json()["play_nonce"]
    clock.advance(seconds=wait_sec)
    r_done = client.post(
        f"/api/materials/{mat_id}/doc-complete",
        json={"play_nonce": nonce, "reached_bottom": True},
        headers=CSRF_HEADERS,
    )
    assert r_done.status_code == 200, r_done.text
    return r_done.json()


# ========== Required T-12 Tests (6) ==========


def test_jump_to_end_does_not_complete(demo_env) -> None:
    """Required test 1: 一步跳到末尾的心跳不会完成."""
    app, clock, settings = demo_env
    course_id, cats, _ = _get_demo_course_info(app)
    video_id = _add_published_video(
        app,
        settings,
        course_id=course_id,
        category_id=cats["教学理论"],
        title="30分钟教学视频",
        duration_sec=Decimal("1800.000"),
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        r_open = client.post(f"/api/materials/{video_id}/open", headers=CSRF_HEADERS)
        assert r_open.status_code == 200
        nonce = r_open.json()["play_nonce"]

        # Immediate jump to end right after open (last_beat_at is NULL -> elapsed=0 -> allowed=0)
        r1 = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 1800.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["accepted_pos_sec"] == 0.0
        assert d1["max_pos_sec"] == 0.0
        assert d1["completed"] is False
        assert d1["course_stage"] == "learning"

        # Wait 10 seconds then jump straight to 1800s -> clamped to 10 + 2 = 12.0s
        clock.advance(seconds=10)
        r2 = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 1800.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["accepted_pos_sec"] == pytest.approx(12.0, abs=1e-3)
        assert d2["max_pos_sec"] == pytest.approx(12.0, abs=1e-3)
        assert d2["completed"] is False
        assert d2["course_stage"] == "learning"


def test_50_heartbeats_within_1_second_capped_at_1_2s(demo_env) -> None:
    """Required test 2: 1 秒内连发 50 次心跳，进度增加不超过 1.2 秒."""
    app, clock, settings = demo_env
    course_id, cats, _ = _get_demo_course_info(app)
    video_id = _add_published_video(
        app,
        settings,
        course_id=course_id,
        category_id=cats["教学理论"],
        title="防刷频视频",
        duration_sec=Decimal("1800.000"),
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        r_open = client.post(f"/api/materials/{video_id}/open", headers=CSRF_HEADERS)
        assert r_open.status_code == 200
        nonce = r_open.json()["play_nonce"]

        # Start playing at t=0
        r0 = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 0.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r0.status_code == 200
        start_max = r0.json()["max_pos_sec"]
        assert start_max == 0.0

        # Send 50 heartbeats spread across exactly 1.0 second (0.02s each), all reporting pos=1800
        last_body: dict[str, Any] = {}
        for _ in range(50):
            clock.advance(seconds=0.02)
            resp = client.post(
                f"/api/materials/{video_id}/heartbeat",
                json={"play_nonce": nonce, "position_sec": 1800.0, "playing": True},
                headers=CSRF_HEADERS,
            )
            assert resp.status_code == 200, resp.text
            last_body = resp.json()

        delta_uniform = last_body["max_pos_sec"] - start_max
        assert delta_uniform <= 1.2
        assert last_body["completed"] is False

        # Also test non-terminating step sizes (50 beats over 1.0s with dt = 1/50 vs 1/49 = 0.020408s)
        # to guarantee Decimal ROUND_DOWN never drifts above 1.2s
        before_tricky = last_body["max_pos_sec"]
        for _ in range(49):
            clock.advance(seconds=1.0 / 49.0)
            resp = client.post(
                f"/api/materials/{video_id}/heartbeat",
                json={"play_nonce": nonce, "position_sec": 1800.0, "playing": True},
                headers=CSRF_HEADERS,
            )
            assert resp.status_code == 200
            last_body = resp.json()
        assert (last_body["max_pos_sec"] - before_tricky) <= 1.2

        # Also test 50 zero-interval bursts (same timestamp): 0.0s increase
        before_burst = last_body["max_pos_sec"]
        for _ in range(50):
            resp = client.post(
                f"/api/materials/{video_id}/heartbeat",
                json={"play_nonce": nonce, "position_sec": 1800.0, "playing": True},
                headers=CSRF_HEADERS,
            )
            assert resp.status_code == 200
            last_body = resp.json()
        assert last_body["max_pos_sec"] == before_burst


def test_30min_video_10s_intervals_completes_at_95_percent(demo_env) -> None:
    """Required test 3: 按 10 秒间隔模拟 30 分钟视频，到 95% 时完成."""
    app, clock, settings = demo_env
    course_id, cats, existing_doc_ids = _get_demo_course_info(app)
    video_id = _add_published_video(
        app,
        settings,
        course_id=course_id,
        category_id=cats["滑行技术"],
        title="完整30分钟视频",
        duration_sec=Decimal("1800.000"),
        required_pct=95,
        now=clock.now(),
    )

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _coach_login(client)
        for doc_id in existing_doc_ids:
            done = _complete_doc(client, clock, doc_id)
            assert done["completed"] is True
            assert done["course_stage"] == "learning"

        r_open = client.post(f"/api/materials/{video_id}/open", headers=CSRF_HEADERS)
        assert r_open.status_code == 200
        open_data = r_open.json()
        assert open_data["beat_interval_sec"] == 10
        assert open_data["completed"] is False
        assert open_data["hls_url"].endswith("/720p/index.m3u8")
        nonce = open_data["play_nonce"]

        # Start playback heartbeat at t=0
        r_start = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 0.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_start.status_code == 200
        assert r_start.json()["completed"] is False

        # Simulate 10s intervals up to 1700s (94.44% < 95%)
        pos = 0
        while pos < 1700:
            clock.advance(seconds=10)
            pos += 10
            resp = client.post(
                f"/api/materials/{video_id}/heartbeat",
                json={"play_nonce": nonce, "position_sec": float(pos), "playing": True},
                headers=CSRF_HEADERS,
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["max_pos_sec"] == pytest.approx(float(pos), abs=1e-3)
            assert body["completed"] is False
            assert body["course_stage"] == "learning"

        # Next 10s beat reaches 1710s == 1800 * 95% -> completed & exam_ready in same transaction!
        clock.advance(seconds=10)
        pos += 10
        assert pos == 1710
        r_complete = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": float(pos), "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_complete.status_code == 200, r_complete.text
        body = r_complete.json()
        assert body["accepted_pos_sec"] == pytest.approx(1710.0, abs=1e-3)
        assert body["max_pos_sec"] == pytest.approx(1710.0, abs=1e-3)
        assert body["completed"] is True
        assert body["course_stage"] == "exam_ready"

        # Course detail reflects exam_ready and 3/3 done
        r_detail = client.get(f"/api/courses/{course_id}")
        assert r_detail.status_code == 200
        detail = r_detail.json()
        assert detail["stage"] == "exam_ready"
        assert detail["done_count"] == 3
        assert detail["required_count"] == 3


def test_two_materials_open_only_newer_accrues_progress(demo_env) -> None:
    """Required test 4: 两个资料同时播放，只有后打开的计进度 (R-23)."""
    app, clock, settings = demo_env
    course_id, cats, _ = _get_demo_course_info(app)
    v1 = _add_published_video(
        app,
        settings,
        course_id=course_id,
        category_id=cats["教学理论"],
        title="视频一",
        duration_sec=Decimal("600.000"),
        now=clock.now(),
    )
    v2 = _add_published_video(
        app,
        settings,
        course_id=course_id,
        category_id=cats["安全规范"],
        title="视频二",
        duration_sec=Decimal("600.000"),
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)

        # Open v1 and start playing
        r_open1 = client.post(f"/api/materials/{v1}/open", headers=CSRF_HEADERS)
        assert r_open1.status_code == 200
        n1 = r_open1.json()["play_nonce"]
        assert (
            client.post(
                f"/api/materials/{v1}/heartbeat",
                json={"play_nonce": n1, "position_sec": 0.0, "playing": True},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )

        # Now open v2 in a second tab -> supersedes n1
        r_open2 = client.post(f"/api/materials/{v2}/open", headers=CSRF_HEADERS)
        assert r_open2.status_code == 200
        n2 = r_open2.json()["play_nonce"]
        assert n2 != n1
        assert (
            client.post(
                f"/api/materials/{v2}/heartbeat",
                json={"play_nonce": n2, "position_sec": 0.0, "playing": True},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )

        clock.advance(seconds=10)

        # Old nonce n1 on v1 -> 409 PLAY_SUPERSEDED
        r_old = client.post(
            f"/api/materials/{v1}/heartbeat",
            json={"play_nonce": n1, "position_sec": 10.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_old.status_code == 409
        assert r_old.json()["error"]["code"] == "PLAY_SUPERSEDED"

        # Trying to spoof v2's newer nonce n2 onto v1 -> also 409 PLAY_SUPERSEDED
        r_spoof = client.post(
            f"/api/materials/{v1}/heartbeat",
            json={"play_nonce": n2, "position_sec": 10.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_spoof.status_code == 409
        assert r_spoof.json()["error"]["code"] == "PLAY_SUPERSEDED"

        # v2 with n2 accrues progress normally
        r_new = client.post(
            f"/api/materials/{v2}/heartbeat",
            json={"play_nonce": n2, "position_sec": 10.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_new.status_code == 200
        assert r_new.json()["max_pos_sec"] == pytest.approx(10.0, abs=1e-3)

        # Confirm in DB: v1 still at 0, v2 at 10
        with _db_session(app) as db:
            coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
            assert coach is not None
            p1 = db.scalar(
                select(Progress).where(
                    Progress.coach_id == coach.id, Progress.material_id == v1, Progress.round == 1
                )
            )
            p2 = db.scalar(
                select(Progress).where(
                    Progress.coach_id == coach.id, Progress.material_id == v2, Progress.round == 1
                )
            )
            assert p1 is not None and p1.max_pos_sec == Decimal("0")
            assert p2 is not None and p2.max_pos_sec == Decimal("10.000")


def test_newly_published_material_reverts_exam_ready_to_learning(demo_env) -> None:
    """Required test 5: 看完后新发布一份资料，开考前状态退回 learning (R-24, states.md §1)."""
    app, clock, _ = demo_env
    course_id, cats, doc_ids = _get_demo_course_info(app)

    with TestClient(app) as client:
        _coach_login(client)
        for doc_id in doc_ids:
            _complete_doc(client, clock, doc_id)

        r_detail = client.get(f"/api/courses/{course_id}")
        assert r_detail.status_code == 200
        assert r_detail.json()["stage"] == "exam_ready"

    # Admin publishes a brand-new doc material while coach has NOT passed yet
    with _db_session(app) as db:
        new_doc = Material(
            course_id=course_id,
            category_id=cats["教学理论"],
            type="doc",
            title="新增补充规范",
            sort=99,
            status="published",
            min_stay_sec=1,
            body_html="<p>新增必学资料内容</p>",
            published_at=clock.now(),
        )
        db.add(new_doc)
        db.commit()
        db.refresh(new_doc)
        new_doc_id = new_doc.id

        coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
        assert coach is not None
        coach_id = coach.id

        # Pre-exam recheck detects missing new material and reverts stage -> learning
        cc = cc_service.get_coach_course(db, coach_id=coach_id, course_id=course_id, lock=True)
        assert cc is not None
        assert cc.stage == cc_service.STAGE_EXAM_READY
        missing = cc_service.recheck_ready_before_exam(db, cc, now=clock.now())
        db.commit()

        assert missing == [new_doc_id]
        db.refresh(cc)
        assert cc.stage == cc_service.STAGE_LEARNING

    # Coach sees stage=learning and 2/3 progress, then completes the new doc -> unlocks exam_ready again
    with TestClient(app) as client:
        _coach_login(client)
        r_after = client.get(f"/api/courses/{course_id}")
        assert r_after.status_code == 200
        d_after = r_after.json()
        assert d_after["stage"] == "learning"
        assert d_after["done_count"] == 2
        assert d_after["required_count"] == 3

        done_new = _complete_doc(client, clock, new_doc_id)
        assert done_new["completed"] is True
        assert done_new["course_stage"] == "exam_ready"

    # If coach HAS already passed (passed_at IS NOT NULL), publishing another new material
    # must NOT revert exam_ready -> learning (states.md §1, R-43).
    with _db_session(app) as db:
        cc = cc_service.get_coach_course(db, coach_id=coach_id, course_id=course_id, lock=True)
        assert cc is not None
        cc.passed_at = clock.now()
        another_doc = Material(
            course_id=course_id,
            category_id=cats["安全规范"],
            type="doc",
            title="过关后新发布的资料",
            sort=100,
            status="published",
            min_stay_sec=1,
            body_html="<p>过关后新增资料</p>",
            published_at=clock.now(),
        )
        db.add(another_doc)
        db.flush()

        missing_after_pass = cc_service.recheck_ready_before_exam(db, cc, now=clock.now())
        db.commit()
        assert missing_after_pass == []
        assert cc.stage == cc_service.STAGE_EXAM_READY


def test_archived_material_in_relearning_counts_as_completed(demo_env) -> None:
    """Required test 6: 重学轮中被下架的资料视为完成 (R-24)."""
    app, clock, _ = demo_env
    course_id, cats, doc_ids = _get_demo_course_info(app)
    assert len(doc_ids) == 2
    m1_id, m2_id = doc_ids[0], doc_ids[1]

    # Add a third published doc in m2's category so archiving m2 keeps course R-45 valid
    with _db_session(app) as db:
        m2_obj = db.scalar(select(Material).where(Material.id == m2_id))
        assert m2_obj is not None
        extra_doc = Material(
            course_id=course_id,
            category_id=m2_obj.category_id,
            type="doc",
            title="同类别备用资料",
            sort=3,
            status="published",
            min_stay_sec=1,
            body_html="<p>备用安全资料</p>",
            published_at=clock.now(),
        )
        db.add(extra_doc)
        db.flush()

        coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
        assert coach is not None

        # Simulate coach failed attempt 1 and entered round 2 relearning with tasks [m1, m2]
        cc = cc_service.get_or_create_coach_course(
            db, coach_id=coach.id, course_id=course_id, now=clock.now(), lock=True
        )
        cc.round = 2
        cc.stage = cc_service.STAGE_RELEARNING
        failed_exam = Exam(
            coach_id=coach.id,
            course_id=course_id,
            round=1,
            attempt_no=1,
            pass_pct=80,
            reveal_policy="after_pass",
            total_count=4,
            started_at=clock.now() - timedelta(minutes=10),
            deadline_at=clock.now() + timedelta(minutes=20),
            submitted_at=clock.now() - timedelta(minutes=5),
            submit_reason="manual",
            correct_count=2,
            score_pct=Decimal("50.00"),
            passed=False,
        )
        db.add(failed_exam)
        db.flush()

        db.add_all(
            [
                RelearnTask(
                    exam_id=failed_exam.id,
                    material_id=m1_id,
                    coach_id=coach.id,
                    course_id=course_id,
                    round=2,
                ),
                RelearnTask(
                    exam_id=failed_exam.id,
                    material_id=m2_id,
                    coach_id=coach.id,
                    course_id=course_id,
                    round=2,
                ),
            ]
        )

        # Admin archives m2 -> per R-24, archived material in relearning counts as completed
        m2_obj.status = "archived"
        db.commit()

    with TestClient(app) as client:
        _coach_login(client)

        # Course detail shows only m1 required (m2 archived -> not blocking, extra_doc not in relearn list)
        r_detail = client.get(f"/api/courses/{course_id}")
        assert r_detail.status_code == 200
        detail = r_detail.json()
        assert detail["round"] == 2
        assert detail["stage"] == "relearning"
        assert detail["required_count"] == 1
        assert detail["done_count"] == 0
        mats_by_id = {m["id"]: m for m in detail["materials"]}
        assert m1_id in mats_by_id and mats_by_id[m1_id]["required"] is True
        assert m2_id not in mats_by_id  # archived material is not shown to coaches

        # Completing ONLY m1 immediately unlocks exam_ready because archived m2 counts as completed!
        done = _complete_doc(client, clock, m1_id)
        assert done["completed"] is True
        assert done["course_stage"] == "exam_ready"

    # Case B: if the ONLY remaining uncompleted relearn material is archived, opening course detail unlocks exam_ready
    with _db_session(app) as db:
        coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
        assert coach is not None
        m1_obj = db.scalar(select(Material).where(Material.id == m1_id))
        assert m1_obj is not None
        cc = cc_service.get_coach_course(db, coach_id=coach.id, course_id=course_id, lock=True)
        assert cc is not None
        cc.round = 3
        cc.stage = cc_service.STAGE_RELEARNING
        failed_exam2 = Exam(
            coach_id=coach.id,
            course_id=course_id,
            round=2,
            attempt_no=2,
            pass_pct=80,
            reveal_policy="after_pass",
            total_count=4,
            started_at=clock.now() - timedelta(minutes=8),
            deadline_at=clock.now() + timedelta(minutes=22),
            submitted_at=clock.now() - timedelta(minutes=3),
            submit_reason="manual",
            correct_count=1,
            score_pct=Decimal("25.00"),
            passed=False,
        )
        db.add(failed_exam2)
        db.flush()
        db.add(
            RelearnTask(
                exam_id=failed_exam2.id,
                material_id=m1_id,
                coach_id=coach.id,
                course_id=course_id,
                round=3,
            )
        )
        m1_obj.status = "archived"
        db.commit()

    with TestClient(app) as client:
        _coach_login(client)
        r_detail3 = client.get(f"/api/courses/{course_id}")
        assert r_detail3.status_code == 200
        assert r_detail3.json()["stage"] == "exam_ready"


# ========== Additional Edge-Case & Specification Tests ==========


def test_pin_change_required_and_r12_course_visibility(demo_env) -> None:
    """Unchanged PIN returns 403 PIN_CHANGE_REQUIRED; non-required or unpublished courses return 404."""
    app, clock, _ = demo_env

    # Create a published ski-only course (测试甲 is snowboard) and an unpublished all-staff course
    with _db_session(app) as db:
        ski_course = Course(
            name="双板专项课",
            sort=2,
            pass_pct=80,
            draw_count=2,
            duration_min=20,
            published=True,
            published_at=clock.now(),
        )
        draft_course = Course(
            name="未发布草稿课",
            sort=3,
            pass_pct=80,
            draw_count=2,
            duration_min=20,
            published=False,
        )
        db.add_all([ski_course, draft_course])
        db.flush()

        db.add(CourseTarget(course_id=ski_course.id, branch=None, team=None, board="ski"))
        db.add(CourseTarget(course_id=draft_course.id, branch=None, team=None, board=None))

        ski_cat = CourseCategory(course_id=ski_course.id, name="教学理论", sort=1)
        draft_cat = CourseCategory(course_id=draft_course.id, name="教学理论", sort=1)
        db.add_all([ski_cat, draft_cat])
        db.flush()

        ski_mat = Material(
            course_id=ski_course.id,
            category_id=ski_cat.id,
            type="doc",
            title="双板资料",
            sort=1,
            status="published",
            min_stay_sec=1,
            body_html="<p>双板</p>",
            published_at=clock.now(),
        )
        draft_mat = Material(
            course_id=draft_course.id,
            category_id=draft_cat.id,
            type="doc",
            title="草稿资料",
            sort=1,
            status="published",
            min_stay_sec=1,
            body_html="<p>草稿</p>",
            published_at=clock.now(),
        )
        db.add_all([ski_mat, draft_mat])
        db.commit()
        ski_course_id, draft_course_id = ski_course.id, draft_course.id
        ski_mat_id, draft_mat_id = ski_mat.id, draft_mat.id

    # Coach c (测试丙, pin_must_change=True) -> 403 PIN_CHANGE_REQUIRED
    with TestClient(app) as client_c:
        _coach_login(client_c, phone="13800000003", name="测试丙", pin="135790")
        r = client_c.get("/api/courses")
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "PIN_CHANGE_REQUIRED"

    # Coach a (测试甲, snowboard) sees 演示课 only, NOT 双板专项课 or 未发布草稿课
    with TestClient(app) as client_a:
        _coach_login(client_a, phone="13800000001", name="测试甲", pin="246810")
        r_list = client_a.get("/api/courses")
        assert r_list.status_code == 200
        names = [c["name"] for c in r_list.json()["items"]]
        assert names == ["演示课"]

        assert client_a.get(f"/api/courses/{ski_course_id}").status_code == 404
        assert client_a.get(f"/api/courses/{draft_course_id}").status_code == 404
        assert client_a.get(f"/api/materials/{ski_mat_id}").status_code == 404
        assert client_a.post(f"/api/materials/{ski_mat_id}/open", headers=CSRF_HEADERS).status_code == 404
        assert client_a.post(f"/api/materials/{draft_mat_id}/open", headers=CSRF_HEADERS).status_code == 404

    # Coach b (测试乙, ski) sees BOTH 演示课 and 双板专项课
    with TestClient(app) as client_b:
        _coach_login(client_b, phone="13800000002", name="测试乙", pin="246810")
        r_list_b = client_b.get("/api/courses")
        assert r_list_b.status_code == 200
        names_b = [c["name"] for c in r_list_b.json()["items"]]
        assert names_b == ["演示课", "双板专项课"]


def test_pause_stops_accrual_seek_back_preserves_max_and_60s_cap(demo_env) -> None:
    """R-21/R-22: playing=False pauses clock; seeking back preserves max_pos; gap > 60s capped at 62s."""
    app, clock, settings = demo_env
    course_id, cats, _ = _get_demo_course_info(app)
    video_id = _add_published_video(
        app,
        settings,
        course_id=course_id,
        category_id=cats["教学理论"],
        title="暂停与回拖测试视频",
        duration_sec=Decimal("600.000"),
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        nonce = client.post(f"/api/materials/{video_id}/open", headers=CSRF_HEADERS).json()["play_nonce"]

        # Start playing at 0s -> advance 10s -> playing=False (pause at 10s)
        client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 0.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        clock.advance(seconds=10)
        r_pause = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 10.0, "playing": False},
            headers=CSRF_HEADERS,
        )
        assert r_pause.status_code == 200
        assert r_pause.json()["max_pos_sec"] == pytest.approx(10.0, abs=1e-3)

        # Stay paused in background for 10 minutes; then resume reporting pos=500 -> clamped to 10.0!
        clock.advance(minutes=10)
        r_resume = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 500.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_resume.status_code == 200
        assert r_resume.json()["accepted_pos_sec"] == pytest.approx(10.0, abs=1e-3)
        assert r_resume.json()["max_pos_sec"] == pytest.approx(10.0, abs=1e-3)

        # Offline gap of 5 minutes while playing -> elapsed capped at 60s + 2s grace = 62s -> max=72s
        clock.advance(minutes=5)
        r_cap = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 500.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_cap.status_code == 200
        assert r_cap.json()["accepted_pos_sec"] == pytest.approx(72.0, abs=1e-3)
        assert r_cap.json()["max_pos_sec"] == pytest.approx(72.0, abs=1e-3)

        # Seek backward to 25s -> accepted=25s, max_pos preserved at 72s, resume_pos becomes 25s
        clock.advance(seconds=5)
        r_back = client.post(
            f"/api/materials/{video_id}/heartbeat",
            json={"play_nonce": nonce, "position_sec": 25.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_back.status_code == 200
        assert r_back.json()["accepted_pos_sec"] == pytest.approx(25.0, abs=1e-3)
        assert r_back.json()["max_pos_sec"] == pytest.approx(72.0, abs=1e-3)

        # Re-open remembers resume_pos_sec=25.0 and max_pos_sec=72.0
        r_reopen = client.post(f"/api/materials/{video_id}/open", headers=CSRF_HEADERS)
        assert r_reopen.status_code == 200
        assert r_reopen.json()["resume_pos_sec"] == pytest.approx(25.0, abs=1e-3)
        assert r_reopen.json()["max_pos_sec"] == pytest.approx(72.0, abs=1e-3)


def test_doc_complete_server_stay_timer_and_reopen_preserves_completed(demo_env) -> None:
    """R-20: doc-complete enforces server-side min_stay_sec and reached_bottom; reopen keeps completed."""
    app, clock, _ = demo_env
    course_id, cats, _ = _get_demo_course_info(app)
    with _db_session(app) as db:
        doc = Material(
            course_id=course_id,
            category_id=cats["教学理论"],
            type="doc",
            title="30秒图文",
            sort=50,
            status="published",
            min_stay_sec=30,
            body_html="<p>需要认真阅读至少 30 秒</p>",
            published_at=clock.now(),
        )
        db.add(doc)
        db.commit()
        db.refresh(doc)
        doc_id = doc.id

    with TestClient(app) as client:
        _coach_login(client)

        r_mat = client.get(f"/api/materials/{doc_id}")
        assert r_mat.status_code == 200
        assert r_mat.json()["body_html"] == "<p>需要认真阅读至少 30 秒</p>"

        nonce = client.post(f"/api/materials/{doc_id}/open", headers=CSRF_HEADERS).json()["play_nonce"]

        # Too early (10s < 30s) -> completed=False, remaining_sec=20
        clock.advance(seconds=10)
        r_early = client.post(
            f"/api/materials/{doc_id}/doc-complete",
            json={"play_nonce": nonce, "reached_bottom": True},
            headers=CSRF_HEADERS,
        )
        assert r_early.status_code == 200
        assert r_early.json()["completed"] is False
        assert r_early.json()["remaining_sec"] == 20

        # Wait past 30s, but reached_bottom=False -> still not completed
        clock.advance(seconds=25)
        r_nobottom = client.post(
            f"/api/materials/{doc_id}/doc-complete",
            json={"play_nonce": nonce, "reached_bottom": False},
            headers=CSRF_HEADERS,
        )
        assert r_nobottom.status_code == 200
        assert r_nobottom.json()["completed"] is False
        assert r_nobottom.json()["remaining_sec"] == 0

        # Now reached_bottom=True -> completes
        r_ok = client.post(
            f"/api/materials/{doc_id}/doc-complete",
            json={"play_nonce": nonce, "reached_bottom": True},
            headers=CSRF_HEADERS,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["completed"] is True
        assert r_ok.json()["remaining_sec"] == 0

        # Reopening does not clear completed state
        r_reopen = client.post(f"/api/materials/{doc_id}/open", headers=CSRF_HEADERS)
        assert r_reopen.status_code == 200
        assert r_reopen.json()["completed"] is True

        # Calling video heartbeat on doc returns 409 INVALID_STATE
        r_wrong = client.post(
            f"/api/materials/{doc_id}/heartbeat",
            json={"play_nonce": r_reopen.json()["play_nonce"], "position_sec": 1.0, "playing": True},
            headers=CSRF_HEADERS,
        )
        assert r_wrong.status_code == 409
        assert r_wrong.json()["error"]["code"] == "INVALID_STATE"


def test_hls_quality_selection_lan_vs_wan_r18(demo_env) -> None:
    """R-18: loopback/LAN IP selects 720p, WAN IP selects 540p on /open."""
    app, clock, settings = demo_env
    course_id, cats, _ = _get_demo_course_info(app)
    video_id = _add_published_video(
        app,
        settings,
        course_id=course_id,
        category_id=cats["教学理论"],
        title="内外网清晰度测试视频",
        duration_sec=Decimal("120.000"),
        now=clock.now(),
    )

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        _coach_login(client)

        # LAN IP (10.1.2.3 via trusted proxy 127.0.0.1) -> 720p
        r_lan = client.post(
            f"/api/materials/{video_id}/open",
            headers={**CSRF_HEADERS, "X-Forwarded-For": "10.1.2.3:54321"},
        )
        assert r_lan.status_code == 200
        assert r_lan.json()["quality"] == "720p"
        assert r_lan.json()["hls_url"].endswith("/720p/index.m3u8")

        # WAN IP (203.0.113.9 via trusted proxy 127.0.0.1) -> 540p
        r_wan = client.post(
            f"/api/materials/{video_id}/open",
            headers={**CSRF_HEADERS, "X-Forwarded-For": "203.0.113.9:54321"},
        )
        assert r_wan.status_code == 200
        assert r_wan.json()["quality"] == "540p"
        assert r_wan.json()["hls_url"].endswith("/540p/index.m3u8")


def test_course_list_and_detail_query_count_no_n_plus_1(demo_env) -> None:
    """T-12 #4: Course list and detail use batched SQL queries (constant query count, no N+1)."""
    app, clock, _ = demo_env

    # Add 4 more published courses with 4 materials each (5 courses total, 18 materials total)
    with _db_session(app) as db:
        for i in range(4):
            c = Course(
                name=f"批量测试课-{i}",
                sort=10 + i,
                pass_pct=80,
                draw_count=2,
                duration_min=20,
                published=True,
                published_at=clock.now(),
            )
            db.add(c)
            db.flush()
            db.add(CourseTarget(course_id=c.id, branch=None, team=None, board=None))
            cat = CourseCategory(course_id=c.id, name="教学理论", sort=1)
            db.add(cat)
            db.flush()
            for j in range(4):
                db.add(
                    Material(
                        course_id=c.id,
                        category_id=cat.id,
                        type="doc",
                        title=f"资料-{i}-{j}",
                        sort=j,
                        status="published",
                        min_stay_sec=1,
                        body_html="<p>内容</p>",
                        published_at=clock.now(),
                    )
                )
        db.commit()
        big_course_id = db.scalar(select(Course.id).where(Course.name == "批量测试课-0"))
        assert big_course_id is not None

    with TestClient(app) as client:
        _coach_login(client)

        sql_statements: list[str] = []

        def _count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            sql_statements.append(statement)

        event.listen(app.state.engine, "before_cursor_execute", _count_sql)
        try:
            # 1. GET /api/courses (auth queries + 1 single course list query)
            sql_statements.clear()
            r_list = client.get("/api/courses")
            assert r_list.status_code == 200
            assert len(r_list.json()["items"]) == 5
            course_queries = [s for s in sql_statements if "FROM courses" in s]
            assert len(course_queries) == 1

            # 2. GET /api/courses/{id} (constant queries regardless of 4+ materials)
            sql_statements.clear()
            r_detail = client.get(f"/api/courses/{big_course_id}")
            assert r_detail.status_code == 200
            assert len(r_detail.json()["materials"]) == 4
            material_queries = [s for s in sql_statements if "FROM materials" in s]
            assert len(material_queries) == 1
        finally:
            event.remove(app.state.engine, "before_cursor_execute", _count_sql)


def test_coach_course_state_machine_transitions(demo_env) -> None:
    """Verify centralized coach_course.py transitions match states.md §1 and reject invalid states."""
    app, clock, _ = demo_env
    course_id, _, doc_ids = _get_demo_course_info(app)

    with _db_session(app) as db:
        coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
        assert coach is not None

        cc = cc_service.get_or_create_coach_course(
            db, coach_id=coach.id, course_id=course_id, now=clock.now(), lock=True
        )
        assert cc.stage == cc_service.STAGE_LEARNING
        assert cc.round == 1

        # Cannot enter exam directly from learning
        with pytest.raises(AppError) as exc_info:
            cc_service.transition_to_in_exam(db, cc, now=clock.now())
        assert exc_info.value.code == ErrorCode.INVALID_STATE.value

        # Mark docs completed in DB and unlock
        for mid in doc_ids:
            db.add(
                Progress(
                    coach_id=coach.id,
                    material_id=mid,
                    round=1,
                    opened_at=clock.now(),
                    completed_at=clock.now(),
                )
            )
        db.flush()
        assert cc_service.maybe_unlock_exam(db, cc, now=clock.now()) is True
        assert cc.stage == cc_service.STAGE_EXAM_READY

        # exam_ready -> in_exam
        cc_service.transition_to_in_exam(db, cc, now=clock.now())
        assert cc.stage == cc_service.STAGE_IN_EXAM

        # Cannot void while in_exam
        with pytest.raises(AppError) as exc_void:
            cc_service.transition_after_exam_void(
                db,
                cc,
                restored_round=1,
                best_pct=None,
                passed_at=None,
                now=clock.now(),
            )
        assert exc_void.value.code == ErrorCode.INVALID_STATE.value

        # in_exam -> relearning (failed before pass)
        needs_relearn = cc_service.transition_after_exam_submit(
            db,
            cc,
            passed=False,
            score_pct=Decimal("50.00"),
            submitted_at=clock.now(),
            now=clock.now(),
        )
        assert needs_relearn is True
        assert cc.stage == cc_service.STAGE_RELEARNING
        assert cc.round == 2
        assert cc.best_pct == Decimal("50.00")
        assert cc.passed_at is None

        # Void failed exam -> restores round=1, stage=exam_ready, best_pct=None
        cc_service.transition_after_exam_void(
            db,
            cc,
            restored_round=1,
            best_pct=None,
            passed_at=None,
            now=clock.now(),
        )
        assert cc.stage == cc_service.STAGE_EXAM_READY
        assert cc.round == 1
        assert cc.best_pct is None

        # Pass attempt -> exam_ready, passed_at set
        cc_service.transition_to_in_exam(db, cc, now=clock.now())
        first_pass_time = clock.advance(minutes=5)
        needs_relearn = cc_service.transition_after_exam_submit(
            db,
            cc,
            passed=True,
            score_pct=Decimal("100.00"),
            submitted_at=first_pass_time,
            now=first_pass_time,
        )
        assert needs_relearn is False
        assert cc.stage == cc_service.STAGE_EXAM_READY
        assert cc.passed_at == first_pass_time
        assert cc.best_pct == Decimal("100.00")

        # Retake and fail after already passing -> stays exam_ready, best_pct preserved, no relearn (R-43)
        cc_service.transition_to_in_exam(db, cc, now=clock.now())
        retake_time = clock.advance(minutes=5)
        needs_relearn = cc_service.transition_after_exam_submit(
            db,
            cc,
            passed=False,
            score_pct=Decimal("25.00"),
            submitted_at=retake_time,
            now=retake_time,
        )
        assert needs_relearn is False
        assert cc.stage == cc_service.STAGE_EXAM_READY
        assert cc.round == 1
        assert cc.passed_at == first_pass_time
        assert cc.best_pct == Decimal("100.00")
        db.commit()
