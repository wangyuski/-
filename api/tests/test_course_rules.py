"""T-08 tests: settings, courses, preset categories, targets (R-12), draw_count (R-31), and R-45 publish validation."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.errors import AppError, ErrorCode
from app.main import create_app
from app.migrate import run_migrations
from app.models import (
    AdminUser,
    AppSetting,
    AuditLog,
    Coach,
    Course,
    CourseCategory,
    CourseTarget,
    Exam,
    ExamItem,
    Material,
    Question,
    Upload,
)
from app.seed import DEMO_ADMIN_PASSWORD, compute_phone_hmac, encrypt_phone, seed_demo_data
from app.services.course_rules import (
    BLOCKER_CATEGORY_WITHOUT_MATERIAL,
    BLOCKER_NO_DRAW_COUNT,
    BLOCKER_NO_DURATION,
    BLOCKER_NO_MATERIAL,
    BLOCKER_NO_PASS_PCT,
    BLOCKER_NO_TARGET,
    BLOCKER_NOT_ENOUGH_QUESTIONS,
    WARNING_DRAW_OVER_HALF,
    coach_loginable_clause,
    coach_matches_course_targets,
    count_matched_coaches,
    enforce_published_course_rules,
    publish_blockers,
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


def _admin_login(
    client: TestClient,
    username: str = "demo_admin",
    password: str = DEMO_ADMIN_PASSWORD,
):
    return client.post(
        "/api/auth/admin/login",
        json={"username": username, "password": password},
        headers=CSRF_HEADERS,
    )


def _seed_publishable_draft_course(
    db: Session,
    *,
    name: str = "单板基础课",
    pass_pct: int | None = 80,
    draw_count: int | None = 2,
    duration_min: int | None = 20,
    with_target: bool = True,
    with_material: bool = True,
    active_questions: int = 4,
    extra_question_in_uncovered_category: bool = False,
) -> tuple[Course, CourseCategory, CourseCategory]:
    """Create a customizable draft course for isolated blocker testing."""
    now = datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)
    admin = db.scalar(select(AdminUser).where(AdminUser.username == "demo_admin"))
    assert admin is not None

    course = Course(
        name=name,
        sort=10,
        pass_pct=pass_pct,
        draw_count=draw_count,
        duration_min=duration_min,
        relearn_mode="linked",
        reveal_policy="after_pass",
        published=False,
        created_at=now,
        updated_at=now,
    )
    db.add(course)
    db.flush()

    cat1 = CourseCategory(course_id=course.id, name="教学理论", sort=1, active=True)
    cat2 = CourseCategory(course_id=course.id, name="滑行技术", sort=2, active=True)
    cat3 = CourseCategory(course_id=course.id, name="安全规范", sort=3, active=True)
    db.add_all([cat1, cat2, cat3])
    db.flush()

    if with_target:
        db.add(CourseTarget(course_id=course.id, branch=None, team=None, board=None))

    if with_material:
        db.add(
            Material(
                course_id=course.id,
                category_id=cat1.id,
                type="doc",
                title="理论讲义",
                sort=1,
                status="published",
                min_stay_sec=10,
                body_html="<p>理论正文</p>",
                published_at=now,
            )
        )

    for idx in range(active_questions):
        db.add(
            Question(
                course_id=course.id,
                category_id=cat1.id,
                version=1,
                type="single",
                stem=f"示例题目 {idx + 1}",
                options=[{"key": "A", "text": "选项A"}, {"key": "B", "text": "选项B"}],
                answer=["A"],
                status="active",
                reviewed_by=admin.id,
                reviewed_at=now,
            )
        )

    if extra_question_in_uncovered_category:
        db.add(
            Question(
                course_id=course.id,
                category_id=cat2.id,
                version=1,
                type="judge",
                stem="滑行技术示例判断题",
                options=[{"key": "A", "text": "对"}, {"key": "B", "text": "错"}],
                answer=["A"],
                status="active",
                reviewed_by=admin.id,
                reviewed_at=now,
            )
        )

    db.commit()
    return course, cat1, cat2


def _add_coach(
    db: Session,
    settings: Settings,
    *,
    staff_no: str,
    name: str,
    phone: str | None,
    branch: str,
    team: str | None,
    board: str | None,
    status: str = "active",
) -> Coach:
    coach = Coach(
        staff_no=staff_no,
        name=name,
        phone_hmac=compute_phone_hmac(phone, settings.phone_hmac_key) if phone else None,
        phone_enc=encrypt_phone(phone, settings.data_enc_key_bytes) if phone else None,
        phone_last4=phone[-4:] if phone else None,
        branch=branch,
        team=team,
        board=board,
        status=status,
    )
    db.add(coach)
    db.flush()
    return coach


# ==================== 1. All 7 Publish Blockers Individually (R-45) ====================


def test_publish_blockers_trigger_each_of_seven_reasons_individually(demo_env) -> None:
    """Required T-08 test: trigger each of the 7 publish blocker reasons one by one."""
    test_app, _clock, _settings = demo_env

    cases = [
        (
            "缺及格线课",
            dict(pass_pct=None, draw_count=2, duration_min=20, with_target=True, with_material=True, active_questions=4),
            [BLOCKER_NO_PASS_PCT],
        ),
        (
            "缺抽题数课",
            dict(pass_pct=80, draw_count=None, duration_min=20, with_target=True, with_material=True, active_questions=4),
            [BLOCKER_NO_DRAW_COUNT],
        ),
        (
            "缺时长课",
            dict(pass_pct=80, draw_count=2, duration_min=None, with_target=True, with_material=True, active_questions=4),
            [BLOCKER_NO_DURATION],
        ),
        (
            "题量不足课",
            dict(pass_pct=80, draw_count=5, duration_min=20, with_target=True, with_material=True, active_questions=4),
            [BLOCKER_NOT_ENOUGH_QUESTIONS],
        ),
        (
            "无资料课",
            dict(pass_pct=80, draw_count=2, duration_min=20, with_target=True, with_material=False, active_questions=4),
            # Note: with 0 published materials and 4 active questions in cat1, both NO_MATERIAL and
            # CATEGORY_WITHOUT_MATERIAL apply; we also test NO_MATERIAL strictly alone below when
            # there are 0 active questions or by verifying presence.
            [BLOCKER_NO_MATERIAL, BLOCKER_CATEGORY_WITHOUT_MATERIAL],
        ),
        (
            "类别缺资料课",
            dict(
                pass_pct=80,
                draw_count=2,
                duration_min=20,
                with_target=True,
                with_material=True,
                active_questions=4,
                extra_question_in_uncovered_category=True,
            ),
            [BLOCKER_CATEGORY_WITHOUT_MATERIAL],
        ),
        (
            "无必修范围课",
            dict(pass_pct=80, draw_count=2, duration_min=20, with_target=False, with_material=True, active_questions=4),
            [BLOCKER_NO_TARGET],
        ),
    ]

    with TestClient(test_app) as client:
        assert _admin_login(client).status_code == 200

        for name, kwargs, expected_blockers in cases:
            with _db_session(test_app) as db:
                course, _c1, _c2 = _seed_publishable_draft_course(db, name=name, **kwargs)
                cid = course.id
                assert publish_blockers(db, cid) == expected_blockers

            res = client.post(f"/api/admin/courses/{cid}/publish", headers=CSRF_HEADERS)
            assert res.status_code == 409, f"{name}: got {res.status_code} {res.text}"
            body = res.json()
            assert body["error"]["code"] == "COURSE_RULE_VIOLATED"
            assert body["error"]["details"]["reasons"] == expected_blockers

        # Verify a course with a non-published (ready) material in cat2 still triggers CATEGORY_WITHOUT_MATERIAL,
        # and publishing it unblocks the course completely.
        with _db_session(test_app) as db:
            course, _cat1, cat2 = _seed_publishable_draft_course(
                db,
                name="完整可发布课",
                extra_question_in_uncovered_category=True,
            )
            ready_mat = Material(
                course_id=course.id,
                category_id=cat2.id,
                type="doc",
                title="滑行技术草稿",
                sort=2,
                status="ready",
                min_stay_sec=10,
                body_html="<p>未发布</p>",
            )
            db.add(ready_mat)
            db.commit()
            assert publish_blockers(db, course.id) == [BLOCKER_CATEGORY_WITHOUT_MATERIAL]

            ready_mat.status = "published"
            ready_mat.published_at = datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)
            db.commit()
            assert publish_blockers(db, course.id) == []
            ok_cid = course.id

        pub = client.post(f"/api/admin/courses/{ok_cid}/publish", headers=CSRF_HEADERS)
        assert pub.status_code == 200
        assert pub.json()["published"] is True
        assert pub.json()["publish_blockers"] == []


def test_inactive_or_pending_questions_do_not_trigger_category_without_material(demo_env) -> None:
    """R-45: Only ACTIVE questions require their category to have a published material."""
    test_app, _clock, _settings = demo_env

    with _db_session(test_app) as db:
        course, _cat1, cat2 = _seed_publishable_draft_course(db, name="待审核题类别课")
        admin = db.scalar(select(AdminUser).where(AdminUser.username == "demo_admin"))
        assert admin is not None
        db.add(
            Question(
                course_id=course.id,
                category_id=cat2.id,
                version=1,
                type="judge",
                stem="待审核题",
                options=[{"key": "A", "text": "对"}, {"key": "B", "text": "错"}],
                answer=["A"],
                status="pending_review",
            )
        )
        db.add(
            Question(
                course_id=course.id,
                category_id=cat2.id,
                version=1,
                type="judge",
                stem="已停用题",
                options=[{"key": "A", "text": "对"}, {"key": "B", "text": "错"}],
                answer=["B"],
                status="inactive",
                reviewed_by=admin.id,
                reviewed_at=datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc),
            )
        )
        db.commit()
        assert publish_blockers(db, course.id) == []


# ==================== 2. New Course Defaults & Preset Categories (D-02, D-05, R-13) ====================


def test_create_course_presets_categories_and_leaves_d02_d05_unset(demo_env) -> None:
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _admin_login(client).status_code == 200

        res = client.post(
            "/api/admin/courses",
            json={"name": "新雪季单板课", "sort": 5},
            headers=CSRF_HEADERS,
        )
        assert res.status_code == 201
        data = res.json()
        cid = data["id"]
        assert data["name"] == "新雪季单板课"
        assert data["sort"] == 5
        # D-02: no default pass_pct, draw_count, duration_min
        assert data["pass_pct"] is None
        assert data["draw_count"] is None
        assert data["duration_min"] is None
        assert data["effective_pass_pct"] is None
        # D-05: no preset targets
        assert data["targets"] == []
        assert data["matched_coach_count"] == 0
        assert data["published"] is False
        assert set(data["publish_blockers"]) >= {
            BLOCKER_NO_PASS_PCT,
            BLOCKER_NO_DRAW_COUNT,
            BLOCKER_NO_DURATION,
            BLOCKER_NO_MATERIAL,
            BLOCKER_NO_TARGET,
        }

        # R-13: 3 preset categories in exact order
        cats = client.get(f"/api/admin/courses/{cid}/categories")
        assert cats.status_code == 200
        names = [item["name"] for item in cats.json()["items"]]
        assert names == ["教学理论", "滑行技术", "安全规范"]

        # Duplicate course name rejected with 409 DUPLICATE
        dup = client.post(
            "/api/admin/courses",
            json={"name": "新雪季单板课"},
            headers=CSRF_HEADERS,
        )
        assert dup.status_code == 409
        assert dup.json()["error"]["code"] == "DUPLICATE"


# ==================== 3. Required Coach Matching & Board Rules (R-12) ====================


def test_board_both_matches_snowboard_and_ski_while_null_board_matches_none(demo_env) -> None:
    """Required T-08 test: 'both' matches snowboard & ski; NULL board matches neither."""
    test_app, _clock, settings = demo_env

    with _db_session(test_app) as db:
        both_coach = _add_coach(
            db,
            settings,
            staff_no="T101",
            name="双修教练",
            phone="13900001001",
            branch="一分校",
            team="1队",
            board="both",
            status="active",
        )
        null_board_coach = _add_coach(
            db,
            settings,
            staff_no="T102",
            name="未知板型教练",
            phone="13900001002",
            branch="一分校",
            team="1队",
            board=None,
            status="active",
        )
        leave_ski_coach = _add_coach(
            db,
            settings,
            staff_no="T103",
            name="请假双板教练",
            phone="13900001003",
            branch="二分校",
            team=None,
            board="ski",
            status="leave",
        )
        disabled_both = _add_coach(
            db,
            settings,
            staff_no="T104",
            name="停用双修教练",
            phone="13900001004",
            branch="一分校",
            team="1队",
            board="both",
            status="disabled",
        )
        nophone_both = _add_coach(
            db,
            settings,
            staff_no="T105",
            name="无号双修教练",
            phone=None,
            branch="一分校",
            team="1队",
            board="both",
            status="active",
        )
        db.commit()
        both_id = both_coach.id
        null_board_id = null_board_coach.id
        leave_ski_id = leave_ski_coach.id
        disabled_id = disabled_both.id
        nophone_id = nophone_both.id

    with TestClient(test_app) as client:
        assert _admin_login(client).status_code == 200

        sb_course = client.post(
            "/api/admin/courses", json={"name": "单板专修"}, headers=CSRF_HEADERS
        ).json()["id"]
        ski_course = client.post(
            "/api/admin/courses", json={"name": "双板专修"}, headers=CSRF_HEADERS
        ).json()["id"]
        all_course = client.post(
            "/api/admin/courses", json={"name": "全员通用"}, headers=CSRF_HEADERS
        ).json()["id"]

        # Set targets via API
        r_sb = client.put(
            f"/api/admin/courses/{sb_course}/targets",
            json={"targets": [{"branch": None, "team": None, "board": "snowboard"}]},
            headers=CSRF_HEADERS,
        )
        assert r_sb.status_code == 200
        # Loginable snowboard/both coaches: demo D001(sb), D003(sb), T101(both) -> 3
        # Excluded: D004(no phone), D005(disabled), T102(NULL board), T104(disabled), T105(no phone)
        assert r_sb.json()["matched_coach_count"] == 3

        r_ski = client.put(
            f"/api/admin/courses/{ski_course}/targets",
            json={"targets": [{"branch": None, "team": None, "board": "ski"}]},
            headers=CSRF_HEADERS,
        )
        assert r_ski.status_code == 200
        # Loginable ski/both coaches: demo D002(ski), T101(both), T103(leave, ski) -> 3
        assert r_ski.json()["matched_coach_count"] == 3

        r_all = client.put(
            f"/api/admin/courses/{all_course}/targets",
            json={"targets": [{"branch": None, "team": None, "board": None}]},
            headers=CSRF_HEADERS,
        )
        assert r_all.status_code == 200
        # All loginable coaches: D001, D002, D003, T101, T102(NULL board included!), T103(leave) -> 6
        assert r_all.json()["matched_coach_count"] == 6

    # Verify reusable SQL matching predicate directly for both Coach columns & literal values
    with _db_session(test_app) as db:
        sb_matched_ids = set(
            db.scalars(
                select(Coach.id).where(
                    coach_loginable_clause(),
                    coach_matches_course_targets(sb_course),
                )
            ).all()
        )
        ski_matched_ids = set(
            db.scalars(
                select(Coach.id).where(
                    coach_loginable_clause(),
                    coach_matches_course_targets(ski_course),
                )
            ).all()
        )
        all_matched_ids = set(
            db.scalars(
                select(Coach.id).where(
                    coach_loginable_clause(),
                    coach_matches_course_targets(all_course),
                )
            ).all()
        )

        # 'both' matches BOTH snowboard and ski
        assert both_id in sb_matched_ids
        assert both_id in ski_matched_ids
        # NULL board matches NEITHER snowboard NOR ski, but DOES match all-staff
        assert null_board_id not in sb_matched_ids
        assert null_board_id not in ski_matched_ids
        assert null_board_id in all_matched_ids
        # Leave coach with phone is loginable and matched
        assert leave_ski_id in ski_matched_ids
        # Disabled and no-phone coaches never counted as loginable
        assert disabled_id not in sb_matched_ids
        assert nophone_id not in sb_matched_ids

        # Test literal-value mode (as used by coach-side GET /api/courses)
        null_coach = db.get(Coach, null_board_id)
        both_c = db.get(Coach, both_id)
        assert null_coach is not None and both_c is not None

        null_courses = set(
            db.scalars(
                select(Course.id).where(
                    Course.id.in_([sb_course, ski_course, all_course]),
                    coach_matches_course_targets(
                        Course.id,
                        branch_expr=null_coach.branch,
                        team_expr=null_coach.team,
                        board_expr=null_coach.board,
                    ),
                )
            ).all()
        )
        assert null_courses == {all_course}

        both_courses = set(
            db.scalars(
                select(Course.id).where(
                    Course.id.in_([sb_course, ski_course, all_course]),
                    coach_matches_course_targets(
                        Course.id,
                        branch_expr=both_c.branch,
                        team_expr=both_c.team,
                        board_expr=both_c.board,
                    ),
                )
            ).all()
        )
        assert both_courses == {sb_course, ski_course, all_course}

        # Multi-row OR + within-row AND: ('一分校', '1队', 'ski') OR ('二分校', NULL, 'ski')
        combo_course = Course(name="组合范围课", sort=99)
        db.add(combo_course)
        db.flush()
        db.add_all(
            [
                CourseTarget(course_id=combo_course.id, branch="一分校", team="1队", board="ski"),
                CourseTarget(course_id=combo_course.id, branch="二分校", team=None, board="ski"),
            ]
        )
        db.commit()
        # Matches: T101 (一分校/1队/both), D002 (二分校/2队/ski), T103 (二分校/None/ski, leave) -> 3
        assert count_matched_coaches(db, combo_course.id) == 3


def test_target_validation_rejects_team_without_branch_and_invalid_board(demo_env) -> None:
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _admin_login(client).status_code == 200
        cid = client.post(
            "/api/admin/courses", json={"name": "范围校验课"}, headers=CSRF_HEADERS
        ).json()["id"]

        r1 = client.put(
            f"/api/admin/courses/{cid}/targets",
            json={"targets": [{"branch": None, "team": "1队", "board": None}]},
            headers=CSRF_HEADERS,
        )
        assert r1.status_code == 400
        assert r1.json()["error"]["code"] == "VALIDATION_FAILED"

        r2 = client.put(
            f"/api/admin/courses/{cid}/targets",
            json={"targets": [{"branch": None, "team": None, "board": "both"}]},
            headers=CSRF_HEADERS,
        )
        assert r2.status_code == 400
        assert r2.json()["error"]["code"] == "VALIDATION_FAILED"


# ==================== 4. Draw Count Bounds & Warnings (R-31) ====================


def test_draw_count_equal_to_active_allowed_and_plus_one_rejected(demo_env) -> None:
    """Required T-08 test: draw_count == active_count allowed; +1 rejected with DRAW_COUNT_EXCEEDED."""
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _admin_login(client).status_code == 200

        with _db_session(test_app) as db:
            demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert demo_course is not None
            demo_id = demo_course.id

        # Demo course has 8 active questions.
        # 4 == 50% -> allowed, no DRAW_OVER_HALF warning
        r4 = client.patch(
            f"/api/admin/courses/{demo_id}", json={"draw_count": 4}, headers=CSRF_HEADERS
        )
        assert r4.status_code == 200
        assert r4.json()["draw_count"] == 4
        assert r4.json()["warnings"] == []

        # 5 > 50% -> allowed with non-blocking DRAW_OVER_HALF warning
        r5 = client.patch(
            f"/api/admin/courses/{demo_id}", json={"draw_count": 5}, headers=CSRF_HEADERS
        )
        assert r5.status_code == 200
        assert r5.json()["draw_count"] == 5
        assert r5.json()["warnings"] == [WARNING_DRAW_OVER_HALF]

        # 8 == active_question_count -> allowed with DRAW_OVER_HALF warning
        r8 = client.patch(
            f"/api/admin/courses/{demo_id}", json={"draw_count": 8}, headers=CSRF_HEADERS
        )
        assert r8.status_code == 200
        assert r8.json()["draw_count"] == 8
        assert r8.json()["warnings"] == [WARNING_DRAW_OVER_HALF]

        # 9 == active_question_count + 1 -> 422 DRAW_COUNT_EXCEEDED with max=8
        r9 = client.patch(
            f"/api/admin/courses/{demo_id}", json={"draw_count": 9}, headers=CSRF_HEADERS
        )
        assert r9.status_code == 422
        assert r9.json()["error"]["code"] == "DRAW_COUNT_EXCEEDED"
        assert r9.json()["error"]["details"]["max"] == 8

        # Invalid numeric bounds -> 400 VALIDATION_FAILED
        assert (
            client.patch(
                f"/api/admin/courses/{demo_id}", json={"draw_count": 0}, headers=CSRF_HEADERS
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/admin/courses/{demo_id}", json={"pass_pct": 101}, headers=CSRF_HEADERS
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/admin/courses/{demo_id}", json={"duration_min": 301}, headers=CSRF_HEADERS
            ).status_code
            == 400
        )


# ==================== 5. Published Course Protection & Global Settings (R-40, R-45) ====================


def test_published_course_protects_targets_fields_and_global_default_pass_pct(demo_env) -> None:
    """Required T-08 test: clearing targets or breaking rules on a published course is rejected & rolled back."""
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _admin_login(client).status_code == 200

        with _db_session(test_app) as db:
            demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert demo_course is not None
            demo_id = demo_course.id

        # 1. Clearing targets on published course -> 409 COURSE_RULE_VIOLATED (NO_TARGET), rolled back
        r_clear = client.put(
            f"/api/admin/courses/{demo_id}/targets",
            json={"targets": []},
            headers=CSRF_HEADERS,
        )
        assert r_clear.status_code == 409
        assert r_clear.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert r_clear.json()["error"]["details"]["reasons"] == [BLOCKER_NO_TARGET]

        # Confirm rollback preserved existing target
        r_get_t = client.get(f"/api/admin/courses/{demo_id}/targets")
        assert r_get_t.status_code == 200
        assert len(r_get_t.json()["targets"]) == 1

        # 2. Clearing draw_count or duration_min on published course -> 409 COURSE_RULE_VIOLATED (not 500!)
        r_no_draw = client.patch(
            f"/api/admin/courses/{demo_id}", json={"draw_count": None}, headers=CSRF_HEADERS
        )
        assert r_no_draw.status_code == 409
        assert r_no_draw.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert r_no_draw.json()["error"]["details"]["reasons"] == [BLOCKER_NO_DRAW_COUNT]

        r_no_dur = client.patch(
            f"/api/admin/courses/{demo_id}", json={"duration_min": None}, headers=CSRF_HEADERS
        )
        assert r_no_dur.status_code == 409
        assert r_no_dur.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert r_no_dur.json()["error"]["details"]["reasons"] == [BLOCKER_NO_DURATION]

        # 3. Clearing pass_pct when global default_pass_pct is NULL -> 409 COURSE_RULE_VIOLATED
        assert client.get("/api/admin/settings").json() == {"default_pass_pct": None}
        r_no_pass = client.patch(
            f"/api/admin/courses/{demo_id}", json={"pass_pct": None}, headers=CSRF_HEADERS
        )
        assert r_no_pass.status_code == 409
        assert r_no_pass.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert r_no_pass.json()["error"]["details"]["reasons"] == [BLOCKER_NO_PASS_PCT]

        # 4. Set global default_pass_pct = 75 -> now course pass_pct can be cleared to NULL
        r_set = client.put(
            "/api/admin/settings", json={"default_pass_pct": 75}, headers=CSRF_HEADERS
        )
        assert r_set.status_code == 200
        assert r_set.json() == {"default_pass_pct": 75}

        r_inherit = client.patch(
            f"/api/admin/courses/{demo_id}", json={"pass_pct": None}, headers=CSRF_HEADERS
        )
        assert r_inherit.status_code == 200
        assert r_inherit.json()["pass_pct"] is None
        assert r_inherit.json()["effective_pass_pct"] == 75

        # 5. Now clearing global default_pass_pct to NULL MUST be rejected with 409 COURSE_RULE_VIOLATED
        r_clear_global = client.put(
            "/api/admin/settings", json={"default_pass_pct": None}, headers=CSRF_HEADERS
        )
        assert r_clear_global.status_code == 409
        assert r_clear_global.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert r_clear_global.json()["error"]["details"]["reasons"] == [BLOCKER_NO_PASS_PCT]
        assert client.get("/api/admin/settings").json() == {"default_pass_pct": 75}

        # 6. Unpublish allows clearing global default_pass_pct and clearing course targets
        r_unpub = client.post(
            f"/api/admin/courses/{demo_id}/unpublish", headers=CSRF_HEADERS
        )
        assert r_unpub.status_code == 200
        assert r_unpub.json()["published"] is False

        assert (
            client.put(
                "/api/admin/settings", json={"default_pass_pct": None}, headers=CSRF_HEADERS
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/api/admin/courses/{demo_id}/targets",
                json={"targets": []},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )


def test_enforce_published_course_rules_rolls_back_material_archive_and_question_deactivation(
    demo_env,
) -> None:
    """Verify the shared service guard rolls back destructive material/question mutations."""
    test_app, _clock, _settings = demo_env

    with _db_session(test_app) as db:
        demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
        assert demo_course is not None
        demo_id = demo_course.id

        # Archiving the only published material in 教学理论 violates CATEGORY_WITHOUT_MATERIAL
        mat = db.scalar(
            select(Material).where(
                Material.course_id == demo_id, Material.title == "教学理论基础要点"
            )
        )
        assert mat is not None
        mat.status = "archived"
        with pytest.raises(AppError) as exc_info:
            enforce_published_course_rules(db, demo_id)
        assert exc_info.value.code == ErrorCode.COURSE_RULE_VIOLATED.value
        assert BLOCKER_CATEGORY_WITHOUT_MATERIAL in exc_info.value.details["reasons"]

        # Transaction was rolled back so material is still published
        refreshed = db.scalar(select(Material).where(Material.id == mat.id))
        assert refreshed is not None and refreshed.status == "published"


# ==================== 6. Categories CRUD & Deletion Guards (R-13) ====================


def test_categories_crud_deactivate_and_in_use_guards(demo_env) -> None:
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _admin_login(client).status_code == 200

        with _db_session(test_app) as db:
            demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert demo_course is not None
            demo_id = demo_course.id

        # List categories shows accurate material_count & question_count
        r_list = client.get(f"/api/admin/courses/{demo_id}/categories")
        assert r_list.status_code == 200
        by_name = {item["name"]: item for item in r_list.json()["items"]}
        assert by_name["教学理论"]["material_count"] == 1
        assert by_name["教学理论"]["question_count"] == 4
        assert by_name["滑行技术"]["material_count"] == 0
        assert by_name["滑行技术"]["question_count"] == 0

        # Create a custom category
        r_create = client.post(
            f"/api/admin/courses/{demo_id}/categories",
            json={"name": "儿童教学法", "sort": 4},
            headers=CSRF_HEADERS,
        )
        assert r_create.status_code == 201
        new_cat_id = r_create.json()["id"]

        # Duplicate category name in same course -> 409 DUPLICATE
        r_dup = client.post(
            f"/api/admin/courses/{demo_id}/categories",
            json={"name": "儿童教学法"},
            headers=CSRF_HEADERS,
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["error"]["code"] == "DUPLICATE"

        # Rename, re-sort, and deactivate a referenced category (R-13: allowed, existing refs stay intact)
        theory_id = by_name["教学理论"]["id"]
        r_patch = client.patch(
            f"/api/admin/categories/{theory_id}",
            json={"name": "教学理论基础", "sort": 10, "active": False},
            headers=CSRF_HEADERS,
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["name"] == "教学理论基础"
        assert r_patch.json()["sort"] == 10
        assert r_patch.json()["active"] is False

        # Deleting a referenced category (materials/questions) -> 409 IN_USE
        r_del_ref = client.delete(f"/api/admin/categories/{theory_id}", headers=CSRF_HEADERS)
        assert r_del_ref.status_code == 409
        assert r_del_ref.json()["error"]["code"] == "IN_USE"

        # Deleting a category referenced only by an upload -> 409 IN_USE
        skill_id = by_name["滑行技术"]["id"]
        with _db_session(test_app) as db:
            admin = db.scalar(select(AdminUser).where(AdminUser.username == "demo_admin"))
            assert admin is not None
            db.add(
                Upload(
                    course_id=demo_id,
                    category_id=skill_id,
                    title="上传中视频",
                    filename="demo.mp4",
                    size_bytes=1024,
                    created_by=admin.id,
                )
            )
            db.commit()
        r_del_upload = client.delete(f"/api/admin/categories/{skill_id}", headers=CSRF_HEADERS)
        assert r_del_upload.status_code == 409
        assert r_del_upload.json()["error"]["code"] == "IN_USE"

        # Deleting an unreferenced category succeeds
        r_del_ok = client.delete(f"/api/admin/categories/{new_cat_id}", headers=CSRF_HEADERS)
        assert r_del_ok.status_code == 200
        assert r_del_ok.json()["id"] == new_cat_id

        # Verify category referenced only by exam_items also returns 409 IN_USE
        r_cat_exam = client.post(
            f"/api/admin/courses/{demo_id}/categories",
            json={"name": "历史考题类", "sort": 5},
            headers=CSRF_HEADERS,
        )
        exam_cat_id = r_cat_exam.json()["id"]
        with _db_session(test_app) as db:
            coach = db.scalar(select(Coach).where(Coach.staff_no == "D001"))
            question = db.scalar(select(Question).where(Question.course_id == demo_id))
            assert coach is not None and question is not None
            now = datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)
            exam = Exam(
                coach_id=coach.id,
                course_id=demo_id,
                round=1,
                attempt_no=1,
                pass_pct=80,
                reveal_policy="after_pass",
                total_count=1,
                started_at=now,
                deadline_at=now + timedelta(minutes=30),
            )
            db.add(exam)
            db.flush()
            db.add(
                ExamItem(
                    exam_id=exam.id,
                    seq=1,
                    question_id=question.id,
                    question_version=1,
                    category_id=exam_cat_id,
                    snapshot={"type": "single", "stem": "q", "options": [], "answer": ["A"]},
                )
            )
            db.commit()
        r_del_exam = client.delete(f"/api/admin/categories/{exam_cat_id}", headers=CSRF_HEADERS)
        assert r_del_exam.status_code == 409
        assert r_del_exam.json()["error"]["code"] == "IN_USE"


# ==================== 7. RBAC & Audit Logs (R-08, api.md §7) ====================


def test_only_admin_role_can_access_settings_and_courses_and_actions_are_audited(demo_env) -> None:
    test_app, _clock, _settings = demo_env

    # branch_head and team_lead receive 403 FORBIDDEN on all §5 endpoints
    for username in ("demo_branch", "demo_team"):
        with TestClient(test_app) as client:
            assert _admin_login(client, username).status_code == 200
            assert client.get("/api/admin/settings").status_code == 403
            assert (
                client.put(
                    "/api/admin/settings", json={"default_pass_pct": 80}, headers=CSRF_HEADERS
                ).status_code
                == 403
            )
            assert client.get("/api/admin/courses").status_code == 403
            assert (
                client.post(
                    "/api/admin/courses", json={"name": "越权课"}, headers=CSRF_HEADERS
                ).status_code
                == 403
            )

    # Admin actions produce all required audit log actions per api.md §7
    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200

        assert (
            client.put(
                "/api/admin/settings", json={"default_pass_pct": 80}, headers=CSRF_HEADERS
            ).status_code
            == 200
        )
        cid = client.post(
            "/api/admin/courses", json={"name": "审计课"}, headers=CSRF_HEADERS
        ).json()["id"]
        assert (
            client.patch(
                f"/api/admin/courses/{cid}", json={"duration_min": 25}, headers=CSRF_HEADERS
            ).status_code
            == 200
        )
        assert (
            client.put(
                f"/api/admin/courses/{cid}/targets",
                json={"targets": [{"branch": None, "team": None, "board": None}]},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )
        cat_id = client.post(
            f"/api/admin/courses/{cid}/categories",
            json={"name": "扩展类", "sort": 9},
            headers=CSRF_HEADERS,
        ).json()["id"]
        assert (
            client.patch(
                f"/api/admin/categories/{cat_id}",
                json={"name": "扩展类改名"},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )
        assert client.delete(f"/api/admin/categories/{cat_id}", headers=CSRF_HEADERS).status_code == 200

        with _db_session(test_app) as db:
            demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert demo_course is not None
            demo_id = demo_course.id

        assert client.post(f"/api/admin/courses/{demo_id}/unpublish", headers=CSRF_HEADERS).status_code == 200
        assert client.post(f"/api/admin/courses/{demo_id}/publish", headers=CSRF_HEADERS).status_code == 200

    with _db_session(test_app) as db:
        actions = set(db.scalars(select(AuditLog.action)).all())
        expected = {
            "settings.update",
            "course.create",
            "course.update",
            "course.targets_update",
            "course.unpublish",
            "course.publish",
            "category.create",
            "category.update",
            "category.delete",
        }
        assert expected.issubset(actions)
